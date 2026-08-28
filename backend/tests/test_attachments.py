"""Attaching a second table to a sheet.

The feature is only worth anything if the model can actually JOIN the two, so
that is what these check — plus the two ways it would silently not work:

  * the projection is already cached, so the new table never gets loaded and
    the model is told a file the user can see in the UI does not exist
  * an attachment is writable, so "clean this up" quietly edits the reference
    data instead of the sheet
"""
import pytest

import app.ai.projection as P
from app.ai.projection import UnsafeSQLError, get_base_projection, run_queries_base, validate_sql
from app.ai.sheet_tools import render_attachments
from app.files.attachments import table_name_from_filename
from app.files.base_store import get_base_file_store
from app.files.ingest import ingest_rows_to_base


@pytest.fixture
def make(tmp_path, monkeypatch):
    """Build base files. Returns a factory: (headers, rows) -> url."""
    store = get_base_file_store()
    monkeypatch.setattr(store, "root", str(tmp_path))
    n = {"i": 0}

    def build(headers, rows):
        n["i"] += 1
        dest = tmp_path / f"b{n['i']}.parquet"
        ingest_rows_to_base(headers, rows, str(dest))
        return store.put(str(dest), f"b{n['i']}.parquet")

    P._base_cache.clear()
    yield build
    P._base_cache.clear()


@pytest.fixture
def sheet(make):
    url = make(
        ["Vendor", "Qty"],
        [["Acme", "10"], ["Globex", "20"], ["Initech", "5"]],
    )
    return url, ["Vendor", "Qty"]


def attach(make, name="vendors"):
    url = make(
        ["Vendor", "Country"],
        [["Acme", "US"], ["Globex", "DE"], ["Umbrella", "UK"]],
    )
    return {"table_name": name, "base_file_url": url,
            "original_filename": f"{name}.csv", "row_count": 3}


# ── The point of the feature ─────────────────────────────────────────────────

def test_the_two_tables_can_be_joined(sheet, make):
    """This is the whole reason attachments exist. Both tables in ONE DuckDB
    connection means a lookup is an ordinary JOIN — no new tool, no new write
    vocabulary, no cross-database anything."""
    url, headers = sheet
    a = attach(make)

    out, _ = run_queries_base(
        url, headers, "S", [],
        [{"purpose": "countries",
          "sql": 'SELECT s."Vendor", v."Country" FROM sheet s '
                 'JOIN vendors v ON v."Vendor" = s."Vendor" ORDER BY 1'}],
        [a],
    )
    assert "Acme" in out and "US" in out
    assert "Globex" in out and "DE" in out
    # Initech is in the sheet but not the vendor list; an inner join drops it.
    assert "Initech" not in out
    # Umbrella is in the vendor list but not the sheet.
    assert "Umbrella" not in out


def test_an_attachment_can_be_queried_on_its_own(sheet, make):
    url, headers = sheet
    out, _ = run_queries_base(
        url, headers, "S", [],
        [{"purpose": "rows", "sql": 'SELECT COUNT(*) AS n FROM vendors'}],
        [attach(make)],
    )
    assert "3" in out


# ── The silent-failure modes ─────────────────────────────────────────────────

def test_attaching_invalidates_an_already_built_projection(sheet, make):
    """THE bug this feature would otherwise ship with.

    The projection is cached per base file and normally walked forward. An
    attachment is not a delta, so nothing in that version number can see it
    arrive — and the model would report a table the user is looking at in the
    UI as not existing.
    """
    url, headers = sheet
    get_base_projection(url, headers, "S", [])       # warm, with NO attachment
    assert url in P._base_cache

    out, _ = run_queries_base(
        url, headers, "S", [],
        [{"purpose": "join", "sql": 'SELECT COUNT(*) AS n FROM vendors'}],
        [attach(make)],
    )
    assert "3" in out


def test_removing_an_attachment_takes_its_table_away(sheet, make):
    """The reverse: a detached table must stop being queryable, or the model
    keeps joining against data the user believes they removed."""
    url, headers = sheet
    a = attach(make)
    run_queries_base(url, headers, "S", [],
                     [{"purpose": "x", "sql": "SELECT * FROM vendors"}], [a])

    out, _ = run_queries_base(
        url, headers, "S", [],
        [{"purpose": "x", "sql": "SELECT * FROM vendors"}], [],
    )
    assert "vendors" in out.lower() and ("error" in out.lower() or "exist" in out.lower())


def test_attachments_are_read_only(sheet, make):
    """Writes are pinned to base_raw, so an attachment cannot be edited even if
    the model tries. Reference data must not be rewritten by "clean this up"."""
    with pytest.raises(UnsafeSQLError):
        validate_sql('UPDATE vendors SET "Country" = \'US\'', allow_write=True)


def test_a_broken_attachment_does_not_take_the_sheet_down(sheet):
    """A base file that has gone missing must cost the model that one table,
    not the entire sheet."""
    url, headers = sheet
    ghost = {"table_name": "gone", "base_file_url": "local://nope.parquet",
             "original_filename": "gone.csv", "row_count": 0}

    out, _ = run_queries_base(
        url, headers, "S", [],
        [{"purpose": "still works", "sql": 'SELECT COUNT(*) AS n FROM sheet'}],
        [ghost],
    )
    assert "3" in out


def test_the_sheet_still_works_with_no_attachments(sheet):
    url, headers = sheet
    out, _ = run_queries_base(
        url, headers, "S", [],
        [{"purpose": "n", "sql": "SELECT COUNT(*) AS n FROM sheet"}], None,
    )
    assert "3" in out


# ── Naming ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "filename, expected",
    [
        ("vendors.csv", "vendors"),
        ("Vendor List (final).xlsx", "vendor_list_final"),
        ("C:\\\\Users\\\\x\\\\prices.csv", "prices"),
        ("2026 budget.csv", "t_2026_budget"),   # a leading digit needs quoting
        ("", "table"),
        ("...", "table"),
    ],
)
def test_table_names_are_writable_by_the_model(filename, expected):
    """Not about SQL safety — DuckDB quotes anything. It's that a model asked to
    spell `"Vendor List (final).csv"` will misquote it."""
    assert table_name_from_filename(filename, set()) == expected


def test_a_repeated_filename_gets_a_distinct_name():
    """Uploading vendors.csv twice must not collide — a shadowed table means
    joining against the wrong data."""
    taken = {"vendors"}
    second = table_name_from_filename("vendors.csv", taken)
    assert second == "vendors_2"
    taken.add(second)
    assert table_name_from_filename("vendors.csv", taken) == "vendors_3"


# ── What the model is told ───────────────────────────────────────────────────

def test_the_prompt_names_the_tables_and_says_they_are_read_only():
    text = render_attachments(
        [{"table_name": "vendors", "row_count": 412,
          "filename": "Vendor List.xlsx", "columns": ["Vendor", "Code"]}]
    )
    assert "vendors" in text
    assert '"Vendor"' in text and '"Code"' in text     # quoted, ready to paste
    assert "412" in text
    assert "READ-ONLY" in text
    assert "JOIN" in text
    # Logged as well as prompted; a Windows cp1252 console raises on non-ASCII.
    text.encode("ascii")


def test_no_attachments_adds_nothing_to_the_prompt():
    """An empty block would still cost tokens on every single call."""
    assert render_attachments([]) == ""
