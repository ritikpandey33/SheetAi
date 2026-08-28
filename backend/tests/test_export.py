"""Export back to .csv / .xlsx.

Written from what actually went wrong while building it, not from the happy
path. Exporting a 6,096-row real sheet produced 23 columns as CSV but only 18
as xlsx, and the xlsx had the first data row where the headings belonged. Both
were DuckDB xlsx-writer behaviours that `HEADER true` fixes, and both are
invisible until a user opens the file — so they are pinned here.
"""
import pytest
import duckdb

import app.ai.projection as P
from app.ai.projection import ROWID
from app.files.base_store import get_base_file_store
from app.files.export import ExportError, export_sheet, safe_filename
from app.files.ingest import ingest_rows_to_base


@pytest.fixture
def make_base(tmp_path, monkeypatch):
    store = get_base_file_store()
    monkeypatch.setattr(store, "root", str(tmp_path))
    n = {"i": 0}

    def build(headers, rows):
        n["i"] += 1
        dest = tmp_path / f"b{n['i']}.parquet"
        ingest_rows_to_base(headers, rows, str(dest))
        url = store.put(str(dest), f"b{n['i']}.parquet")
        P._base_cache.clear()
        return url

    yield build
    P._base_cache.clear()


def read_back(path, fmt):
    """(column names, rows) as another tool would see the exported file."""
    con = duckdb.connect()
    if fmt == "xlsx":
        con.execute("INSTALL excel; LOAD excel;")
        rel = con.execute(f"SELECT * FROM read_xlsx('{path}', header=true)")
    else:
        rel = con.execute(f"SELECT * FROM read_csv_auto('{path}', all_varchar=true)")
    rows = rel.fetchall()
    cols = [d[0] for d in rel.description]
    con.close()
    return cols, rows


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_headings_survive(make_base, tmp_path, fmt):
    """The first row of the export must be the HEADINGS.

    Without HEADER true, DuckDB writes no header row: the first data row is
    read back as the column names, so the user's row 1 vanishes and their
    headings are replaced by its values.
    """
    url = make_base(["Vendor", "Qty"], [["Acme", "10"], ["Globex", "20"]])
    out = export_sheet(url, [], fmt, out_dir=str(tmp_path / "out"))

    cols, rows = read_back(out, fmt)
    assert cols == ["Vendor", "Qty"]
    assert len(rows) == 2
    assert rows[0][0] == "Acme"


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_entirely_empty_columns_are_kept(make_base, tmp_path, fmt):
    """A column that is blank all the way down is still a column.

    The xlsx writer drops one whose every cell is empty — seven of them on a
    real sheet, which is how a 23-column export came back as 18. The header row
    gives each column one non-blank cell, so the shape survives.
    """
    url = make_base(["Vendor", "Notes", "Flag"], [["Acme", "", ""], ["Globex", "", ""]])
    out = export_sheet(url, [], fmt, out_dir=str(tmp_path / "out"))

    cols, _ = read_back(out, fmt)
    assert cols == ["Vendor", "Notes", "Flag"]


def test_identifiers_are_not_retyped(make_base, tmp_path):
    """"007" leaves as "007".

    We export base_raw, not the typed `sheet` view. Typing is a read-time
    interpretation for querying; exporting it would hand back 7 and silently
    destroy an identifier.
    """
    url = make_base(["Code"], [["007"], ["0080"]])
    out = export_sheet(url, [], "csv", out_dir=str(tmp_path / "out"))

    _, rows = read_back(out, "csv")
    assert [r[0] for r in rows] == ["007", "0080"]


def test_rowid_is_not_exported(make_base, tmp_path):
    """__rowid is our spine, not a column the user asked for."""
    url = make_base(["Vendor"], [["Acme"]])
    out = export_sheet(url, [], "csv", out_dir=str(tmp_path / "out"))

    cols, _ = read_back(out, "csv")
    assert ROWID not in cols


def test_exports_current_state_not_the_base(make_base, tmp_path):
    """Deltas are replayed first — otherwise the user downloads the mess they
    just paid us to clean up."""
    url = make_base(["City"], [["  paris "], ["london"]])
    deltas = [{"op": "sql", "payload": {"sql": "UPDATE base_raw SET City = trim(City)"}}]
    out = export_sheet(url, deltas, "csv", out_dir=str(tmp_path / "out"))

    _, rows = read_back(out, "csv")
    assert [r[0] for r in rows] == ["paris", "london"]


def test_row_order_is_preserved(make_base, tmp_path):
    """Ordered by __rowid: the export matches what the grid shows."""
    url = make_base(["N"], [[str(i)] for i in range(50)])
    out = export_sheet(url, [], "csv", out_dir=str(tmp_path / "out"))

    _, rows = read_back(out, "csv")
    assert [r[0] for r in rows] == [str(i) for i in range(50)]


def test_unknown_format_is_rejected(make_base, tmp_path):
    """Rejected, not guessed at — a wrong guess writes a file the user cannot
    open and calls it a success."""
    url = make_base(["N"], [["1"]])
    with pytest.raises(ExportError):
        export_sheet(url, [], "pdf", out_dir=str(tmp_path / "out"))


@pytest.mark.parametrize(
    "name",
    ['Q3 "final", v2', "bad\r\nname", "AUX / BOILER", "été 2026"],
)
def test_download_name_carries_nothing_that_breaks_a_header(name):
    """Sheet names come from uploaded files. A quote, comma or newline in one
    either breaks Content-Disposition or, with a crafted name, injects a second
    header — so none of them may survive."""
    out = safe_filename(name, "xlsx")
    assert out.endswith(".xlsx")
    assert not (set(out) & set('",;\r\n\\/'))


@pytest.mark.parametrize("name", ["", "   ", None])
def test_download_name_always_exists(name):
    """An unnamed sheet still has to download as something openable."""
    assert safe_filename(name, "csv") == "sheet.csv"


def test_download_name_stays_readable():
    """Sanitizing must not turn a perfectly good name into mush — the user
    should recognise the file in their downloads folder."""
    assert safe_filename("Q3 Deliveries", "xlsx") == "Q3 Deliveries.xlsx"
