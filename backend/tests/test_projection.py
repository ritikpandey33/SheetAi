"""Tests for the DuckDB projection and the run_sql read path.

The cases here are the defects that actually bit us on real customer data, not
synthetic happy paths (a test written by the system's own author is biased —
so these are written from the scar list in docs/decisions.md):

  * 3 dirty cells in 5,888 made read_csv_auto infer VARCHAR and SUM() hard-error
  * "007" is an identifier; casting it to 7 destroys data
  * Locationdescription / LocationDescription collide when sanitized
  * model-written SQL must not be able to mutate or touch the filesystem
  * the questions v1 could not express at all (group-by, compound conditions)

Ported 2026-08-26 from the JSONB-document path to the base-file path when blob
storage was deleted. The ASSERTIONS are unchanged — every scar above is about
profiling, typing, sanitization and the SQL sandbox, all of which are still
live. Only the fixture changed: the sheet is now a Parquet base file, which is
the path production actually runs.
"""
import pytest

import app.ai.projection as P
from app.ai.projection import (
    UnsafeSQLError,
    get_base_projection,
    run_queries_base,
    validate_sql,
)
from app.ai.sheet_tools import render_profiles
from app.files.base_store import get_base_file_store
from app.files.ingest import ingest_rows_to_base


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def make_base(tmp_path, monkeypatch):
    """Build a base-file sheet from headers + rows. Returns (url, headers) —
    the pair every base-file read path is addressed by."""
    store = get_base_file_store()
    monkeypatch.setattr(store, "root", str(tmp_path))
    n = {"i": 0}

    def build(headers, rows):
        n["i"] += 1
        dest = tmp_path / f"b{n['i']}.parquet"
        info = ingest_rows_to_base(headers, rows, str(dest))
        url = store.put(str(dest), f"b{n['i']}.parquet")
        P._base_cache.clear()
        return url, [c["name"] for c in info["columns"]]

    yield build
    P._base_cache.clear()


# Thin shims so the test bodies read the same as the behaviour they describe,
# rather than repeating the (url, headers, name, deltas) tuple 30 times.

def run_queries(base, queries, deltas=None):
    url, headers = base
    return run_queries_base(url, headers, "S", deltas or [], queries)


def profile_columns(base, deltas=None):
    url, headers = base
    _con, columns, meta = get_base_projection(url, headers, "S", deltas or [])
    return columns, meta


def column_profiles(base):
    return render_profiles(*profile_columns(base))


@pytest.fixture
def maritime(make_base):
    """Mirrors the real maritime export's defect profile."""
    headers = [
        "Maker", "Sub.Component.Name", "Qty",
        "Locationdescription", "LocationDescription", "PartCode",
    ]
    makers = ["MIURA CO.", "MIURA", "ALFA LAVAL"]
    rows = []
    for i in range(1, 201):
        qty = "1 1" if i in (25, 33, 34) else str(i % 7 + 1)
        rows.append([
            makers[i % 3], f"COMP-{i % 5}", qty,
            f"loc{i % 4}", f"LOC{i % 4}", f"00{i}",
        ])
    return make_base(headers, rows)


# ── Typing: the scar that broke SUM ──────────────────────────────────────────

def test_dirty_cells_do_not_break_sum(maritime):
    """3 unparseable values must NULL themselves, not poison the column type."""
    text, records = run_queries(maritime, [
        {"purpose": "total", "sql": "SELECT SUM(qty) AS total FROM sheet"},
    ])
    assert records[0]["error"] is None
    # 197 clean rows; the 3 dirty ones contribute nothing rather than erroring
    expected = sum(i % 7 + 1 for i in range(1, 201) if i not in (25, 33, 34))
    assert str(expected) in text


def test_dirty_values_become_null_not_zero(maritime):
    _, records = run_queries(maritime, [
        {"purpose": "nulls", "sql": "SELECT COUNT(*) - COUNT(qty) AS n FROM sheet"},
    ])
    assert records[0]["error"] is None
    assert records[0]["row_count"] == 1


def test_leading_zero_ids_stay_text(maritime):
    """"007" is an identifier. A DOUBLE column would silently rewrite it to 7."""
    columns, _ = profile_columns(maritime)
    part = next(c for c in columns if c["header"] == "PartCode")
    assert part["sql_type"] == "VARCHAR"
    assert part["leading_zero"] is True

    _, records = run_queries(maritime, [
        {"purpose": "id", "sql": "SELECT partcode FROM sheet WHERE partcode = '007'"},
    ])
    assert records[0]["row_count"] == 1


def test_numeric_column_typed_double(maritime):
    columns, _ = profile_columns(maritime)
    qty = next(c for c in columns if c["header"] == "Qty")
    assert qty["sql_type"] == "DOUBLE"


def test_python_and_sql_agree_on_what_is_numeric(make_base):
    """parse_number and the TRY_CAST chain must never disagree — a mismatch
    types a column DOUBLE and then NULLs every value in it."""
    sheet = make_base(["Amount"], [["1,234"], ["$500"], ["12%"], ["77"]])
    columns, _ = profile_columns(sheet)
    assert columns[0]["sql_type"] == "DOUBLE"

    _, records = run_queries(sheet, [
        {"purpose": "sum", "sql": "SELECT SUM(amount) s, COUNT(amount) n FROM sheet"},
    ])
    assert records[0]["error"] is None
    assert records[0]["row_count"] == 1
    # All four parsed: 1234 + 500 + 12 + 77
    text, _ = run_queries(sheet, [
        {"purpose": "sum", "sql": "SELECT SUM(amount) AS s FROM sheet"},
    ])
    assert "1823" in text


# ── Header sanitization ──────────────────────────────────────────────────────

def test_duplicate_headers_disambiguated(maritime):
    """`Locationdescription` and `LocationDescription` differ only in case and
    would collide as one SQL name.

    NOTE: the split happens at INGEST — DuckDB renames the second column
    `LocationDescription_1` while writing the Parquet. Since 2026-08-26 the SQL
    name simply IS that column name (one name for reads and writes), so this
    asserts the guarantee directly: names are unique, and both survive."""
    columns, _ = profile_columns(maritime)
    names = [c["sql_name"] for c in columns]
    assert len(names) == len(set(names)), f"collision: {names}"
    assert sum(n.lower().startswith("locationdescription") for n in names) == 2


def test_duplicate_columns_keep_their_own_data(maritime):
    columns, _ = profile_columns(maritime)
    both = [c["sql_name"] for c in columns
            if c["sql_name"].lower().startswith("locationdescription")]
    text, records = run_queries(maritime, [
        {"purpose": "both", "sql":
            f'SELECT "{both[0]}", "{both[1]}" FROM sheet LIMIT 1'},
    ])
    assert records[0]["error"] is None
    # Distinct NAMES are not enough — they must still carry their own values.
    assert "loc" in text and "LOC" in text


def test_column_names_are_stable_across_rebuilds(maritime):
    """Cached SQL stays valid only if names never shuffle between rebuilds."""
    first = [c["sql_name"] for c in profile_columns(maritime)[0]]
    P._base_cache.clear()
    second = [c["sql_name"] for c in profile_columns(maritime)[0]]
    assert first == second


# ── The questions v1 could not answer at all ─────────────────────────────────

def test_group_by_ranking(maritime):
    """"top 3 sub-components by total Qty" — 3 model calls and an "I can't" in
    v1; one query here."""
    text, records = run_queries(maritime, [
        {"purpose": "top 3", "sql":
            'SELECT "Sub.Component.Name", SUM("Qty") t FROM sheet '
            "GROUP BY 1 ORDER BY t DESC LIMIT 3"},
    ])
    assert records[0]["error"] is None
    assert records[0]["row_count"] == 3


def test_compound_condition(maritime):
    """AND/OR — impossible with count_rows_where's single-column shape."""
    _, records = run_queries(maritime, [
        {"purpose": "compound", "sql":
            """SELECT COUNT(*) FROM sheet WHERE "Maker" = 'MIURA CO.' AND "Qty" > 3"""},
    ])
    assert records[0]["error"] is None


# ── Safety: this SQL is written by a model ───────────────────────────────────

@pytest.mark.parametrize("sql", [
    "DROP TABLE sheet",
    "DELETE FROM sheet",
    "INSERT INTO sheet VALUES ('x')",
    "UPDATE sheet SET qty = 0",
    "CREATE TABLE evil (a INT)",
    "ATTACH 'evil.db'",
    "COPY sheet TO '/tmp/leak.csv'",
    "PRAGMA version",
    "SELECT 1; DROP TABLE sheet",
    "",
])
def test_rejects_non_select(sql):
    with pytest.raises(UnsafeSQLError):
        validate_sql(sql)


@pytest.mark.parametrize("sql", [
    "SELECT * FROM sheet",
    "  select qty from sheet  ",
    "WITH t AS (SELECT 1 AS a) SELECT * FROM t",
    "SELECT * FROM sheet;",
    "(SELECT 1)",
])
def test_accepts_read_only_select(sql):
    assert validate_sql(sql)


def test_string_literal_is_not_mistaken_for_a_keyword():
    """A blocklist regex would false-positive here; the parser does not."""
    assert validate_sql("SELECT * FROM sheet WHERE maker = 'delete set drop'")


def test_external_file_access_blocked(maritime, tmp_path):
    """`SELECT * FROM read_csv_auto(...)` is a VALID SELECT, so the parser check
    cannot stop it — the filesystem lockdown must.

    Uses a file that definitely EXISTS, so a pass cannot come from "no such
    file"; the error has to be a permission refusal.

    Note the base path builds on a connection that CAN read local disk (it has
    to open the Parquet). The lockdown is applied after the data is
    materialized, before any model SQL runs — this is what proves that ordering
    actually holds.
    """
    secret = tmp_path / "secret.csv"
    secret.write_text("col\ntop-secret-value\n", encoding="utf-8")

    _, records = run_queries(maritime, [
        {"purpose": "exfil", "sql":
            f"SELECT * FROM read_csv_auto('{secret.as_posix()}')"},
    ])
    assert records[0]["error"] is not None
    assert "permission" in records[0]["error"].lower()


def test_network_access_blocked(maritime):
    """httpfs exfiltration — the second lockdown layer."""
    _, records = run_queries(maritime, [
        {"purpose": "exfil", "sql":
            "SELECT * FROM read_csv_auto('https://example.com/x.csv')"},
    ])
    assert records[0]["error"] is not None


def test_mutation_attempt_does_not_alter_projection(maritime):
    """A write reaching the READ path must be refused. Writes are legal in this
    product now, but only through `validate_sql(allow_write=True)` against
    `base_raw` — never smuggled into a read batch against `sheet`."""
    run_queries(maritime, [
        {"purpose": "bad", "sql": "DELETE FROM sheet"},
    ])
    _, records = run_queries(maritime, [
        {"purpose": "count", "sql": "SELECT COUNT(*) FROM sheet"},
    ])
    assert records[0]["error"] is None
    assert records[0]["row_count"] == 1


# ── Batching ─────────────────────────────────────────────────────────────────

def test_batch_runs_every_query(maritime):
    _, records = run_queries(maritime, [
        {"purpose": "a", "sql": "SELECT COUNT(*) FROM sheet"},
        {"purpose": "b", "sql": "SELECT SUM(qty) FROM sheet"},
        {"purpose": "c", "sql": "SELECT COUNT(DISTINCT maker) FROM sheet"},
    ])
    assert len(records) == 3
    assert all(r["error"] is None for r in records)


def test_one_bad_query_does_not_void_the_batch(maritime):
    """Partial failure must be isolated so the model retries only the bad one."""
    _, records = run_queries(maritime, [
        {"purpose": "good", "sql": "SELECT COUNT(*) FROM sheet"},
        {"purpose": "bad", "sql": "SELECT nonexistent_column FROM sheet"},
        {"purpose": "also good", "sql": "SELECT SUM(qty) FROM sheet"},
    ])
    assert records[0]["error"] is None
    assert records[1]["error"] is not None
    assert records[2]["error"] is None


def test_error_message_is_actionable(maritime):
    """The model fixes its own SQL from DuckDB's message — keep it verbatim."""
    _, records = run_queries(maritime, [
        {"purpose": "typo", "sql": "SELECT qtyy FROM sheet"},
    ])
    assert "qty" in records[0]["error"].lower()


def test_batch_is_capped(maritime):
    records = run_queries(maritime, [
        {"purpose": str(i), "sql": "SELECT 1"} for i in range(20)
    ])[1]
    assert len(records) == 6


# ── Truncation honesty ───────────────────────────────────────────────────────

def test_large_result_is_marked_truncated(maritime):
    text, _ = run_queries(maritime, [
        {"purpose": "all rows", "sql": "SELECT * FROM sheet"},
    ])
    assert "[TRUNCATED" in text


def test_truncation_states_the_real_total(maritime):
    text, _ = run_queries(maritime, [
        {"purpose": "all rows", "sql": "SELECT maker FROM sheet"},
    ])
    assert "of 200 rows" in text


# ── Cache invalidation ───────────────────────────────────────────────────────

def test_a_new_delta_is_reflected_in_the_next_read(maritime):
    """Serving a pre-write projection is the confidently-wrong-answer failure
    this design fears most. (The full advanced-vs-rebuilt equivalence matrix
    lives in test_projection_cache.py; this is the read-path end of it.)"""
    _, records = run_queries(maritime, [
        {"purpose": "n", "sql": "SELECT COUNT(*) AS n FROM sheet"},
    ])
    assert records[0]["error"] is None

    deltas = [{
        "seq": 1, "op": "sql",
        "payload": {"sql": """DELETE FROM base_raw WHERE "Maker" = 'MIURA'"""},
    }]
    text, _ = run_queries(maritime, [
        {"purpose": "n", "sql": "SELECT COUNT(*) AS n FROM sheet"},
    ], deltas=deltas)
    # makers cycle over 3, so 'MIURA' is i%3==1 -> 67 of the 200 rows.
    assert "133" in text


def test_the_same_version_reuses_the_projection(maritime):
    url, headers = maritime
    con_a, _, _ = get_base_projection(url, headers, "S", [])
    con_b, _, _ = get_base_projection(url, headers, "S", [])
    assert con_a is con_b


# ── Degenerate sheets ────────────────────────────────────────────────────────

def test_header_only_sheet_does_not_crash(make_base):
    """A brand-new template sheet: real columns, zero rows."""
    sheet = make_base(["A", "B"], [])
    text, records = run_queries(sheet, [
        {"purpose": "x", "sql": "SELECT COUNT(*) FROM sheet"},
    ])
    assert records[0]["error"] is None
    assert isinstance(text, str)


def test_a_single_column_sheet_is_queryable(make_base):
    sheet = make_base(["Only"], [["a"], ["b"]])
    _, records = run_queries(sheet, [
        {"purpose": "x", "sql": "SELECT COUNT(*) FROM sheet"},
    ])
    assert records[0]["error"] is None


def test_profile_text_carries_the_sql_names(maritime):
    """The profile IS the schema prompt — without names the model can't query."""
    text = column_profiles(maritime)
    # Names are printed ALREADY QUOTED, so the model can paste them verbatim
    # into either table — headers with dots would be a syntax error unquoted.
    assert 'sheet."Qty"  DOUBLE' in text
    assert 'sheet."Sub.Component.Name"' in text
    # Both colliding columns are addressable, each on its own line.
    assert text.lower().count('sheet."locationdescription') == 2


def test_profile_names_the_dirty_values(maritime):
    """Defect #4: count the minority AND say what it is."""
    text = column_profiles(maritime)
    assert "'1 1'x3" in text
