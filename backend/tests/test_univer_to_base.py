"""Univer snapshot -> base file. The bridge that let blob storage be deleted.

Templates, PDF extractions and browser-parsed imports all arrive as a Univer
snapshot. They used to be stored as JSON in `sheets.sheet_data`, which meant the
AI could not query or edit them once writes became generated SQL (D22). They are
now converted at creation, so every sheet in the product is a Parquet base.
"""
import duckdb
import pytest

from app.files.ingest import univer_to_rows, ingest_rows_to_base


def snap(cell_data):
    return {"sheets": {"s1": {"cellData": cell_data}}, "sheetOrder": ["s1"]}


def cells(rows):
    """[[a, b], ...] -> Univer cellData."""
    return {
        str(r): {str(c): {"v": v} for c, v in enumerate(row) if v is not None}
        for r, row in enumerate(rows)
    }


# ── extraction ──────────────────────────────────────────────────────────────

def test_headers_and_rows_come_out_in_order():
    h, r = univer_to_rows(snap(cells([
        ["Vendor", "Qty"],
        ["Acme", "10"],
        ["Globex", "n/a"],
    ])))
    assert h == ["Vendor", "Qty"]
    assert r == [["Acme", "10"], ["Globex", "n/a"]]


def test_a_revision_tag_above_the_table_is_not_the_header():
    """THE REAL FILE. `Capital_spares.xlsx` opens with `1.24` alone above 12
    real headers. Assuming row 0 is the header produced a column literally named
    "1.24", eleven columns named "Column 2".."Column 12", and pushed the real
    headers down into the data. Reproduced in the running app on 2026-08-26."""
    headers = ["PartNumber", "AltPartNumber", "PartDesc", "AltPartDesc",
               "DrgNo", "PositionNo", "ModelNumber", "OfficeNumber",
               "WeightKG", "LeadTime", "Rating", "Critical"]
    data = ["cc83", "", "Incinerator", "Marine", "2", "", "20x2.6",
            "O Seal Ring", "", "", "", ""]
    h, r = univer_to_rows(snap(cells([["1.24"] + [""] * 11, headers, data])))
    assert h == headers
    assert r == [data]


def test_a_narrow_table_keeps_its_first_row_as_the_header():
    """The other side of the trade. At two columns there is no density signal:
    a real header with one blank (`["Vendor", ""]`) looks exactly as sparse as a
    revision tag, and the old threshold skipped it — silently eating the first
    DATA row. Row 0 wins at that width."""
    h, r = univer_to_rows(snap(cells([["Vendor", ""], ["Acme", "x"]])))
    assert h == ["Vendor", "Column 2"]
    assert r == [["Acme", "x"]]        # <- the row that must not disappear


def test_whole_numbers_do_not_gain_a_decimal_point():
    """Excel stores integers as doubles, so a browser-parsed sheet sends `0`
    as the JSON number 0.0. Naively stringified that becomes "0.0", and every
    whole number in the file imports with a spurious decimal — reproduced in a
    real upload whose Pos.No. column was stored as 0.0 / 4.0 / -24.0.

    Genuine decimals must survive untouched."""
    cd = {"0": {"0": {"v": "Qty"}, "1": {"v": "Price"}},
          "1": {"0": {"v": 0.0}, "1": {"v": 4.5}},
          "2": {"0": {"v": -24.0}, "1": {"v": 1234.0}}}
    _h, r = univer_to_rows(snap(cd))
    assert r == [["0", "4.5"], ["-24", "1234"]]


def test_blank_rows_are_dropped_not_stored():
    """Univer snapshots carry padding rows; storing them would invent data."""
    h, r = univer_to_rows(snap(cells([
        ["Vendor"], ["Acme"], [""], [None], ["Globex"],
    ])))
    assert r == [["Acme"], ["Globex"]]


def test_an_unnamed_column_still_gets_an_addressable_name():
    """A column with no header must still be nameable in SQL."""
    h, _r = univer_to_rows(snap(cells([["Vendor", "", "Qty"], ["Acme", "x", "1"]])))
    assert h == ["Vendor", "Column 2", "Qty"]


def test_duplicate_headers_are_disambiguated():
    """Two columns called "Qty" would collide as Parquet column names."""
    h, _r = univer_to_rows(snap(cells([["Qty", "Qty", "QTY"], ["1", "2", "3"]])))
    assert h == ["Qty", "Qty 2", "QTY 3"]
    assert len({n.lower() for n in h}) == 3


def test_an_empty_snapshot_yields_nothing_rather_than_guessing():
    assert univer_to_rows(snap({})) == ([], [])
    assert univer_to_rows({}) == ([], [])


# ── the parquet build ───────────────────────────────────────────────────────

def test_rows_become_a_parquet_base_with_rowids(tmp_path):
    dest = tmp_path / "b.parquet"
    info = ingest_rows_to_base(["Vendor", "Qty"], [["Acme", "10"], ["Globex", "n/a"]], str(dest))

    assert info["row_count"] == 2
    assert [c["name"] for c in info["columns"]] == ["Vendor", "Qty"]

    con = duckdb.connect()
    rows = con.execute("SELECT * FROM read_parquet(?)", [str(dest)]).fetchall()
    # __rowid is assigned here, once, and is the spine every later layer keys on.
    assert rows == [(1, "Acme", "10"), (2, "Globex", "n/a")]


def test_values_are_stored_as_text_exactly_as_they_arrived(tmp_path):
    """Same rule as CSV ingest: no typing at write time, or the cleaning agent
    can never see the dirty value it is supposed to fix."""
    dest = tmp_path / "b.parquet"
    ingest_rows_to_base(["Qty"], [["007"], ["$1,234.50"], ["n/a"]], str(dest))
    con = duckdb.connect()
    got = [r[1] for r in con.execute("SELECT * FROM read_parquet(?)", [str(dest)]).fetchall()]
    assert got == ["007", "$1,234.50", "n/a"]


def test_a_header_only_template_is_a_valid_base(tmp_path):
    """A new template sheet has columns and no rows. That must produce a real
    base file — a sheet without one would fall back to a mode that is gone."""
    dest = tmp_path / "t.parquet"
    info = ingest_rows_to_base(["Date", "Amount", "Notes"], [], str(dest))
    assert info["row_count"] == 0
    assert [c["name"] for c in info["columns"]] == ["Date", "Amount", "Notes"]


def test_ragged_rows_are_padded_to_the_header_width(tmp_path):
    """A short row would make DuckDB reject the whole file."""
    dest = tmp_path / "b.parquet"
    info = ingest_rows_to_base(["A", "B", "C"], [["1"], ["1", "2", "3", "4"]], str(dest))
    assert info["row_count"] == 2
    con = duckdb.connect()
    rows = con.execute("SELECT * FROM read_parquet(?)", [str(dest)]).fetchall()
    # A missing field reads back as NULL, not "" — the same thing an uploaded
    # CSV produces for `1,,`. Identical by construction: both paths run through
    # ingest_csv_to_base.
    assert rows == [(1, "1", None, None), (2, "1", "2", "3")]


def test_a_quote_or_comma_in_a_value_survives_the_round_trip(tmp_path):
    """The conversion goes through CSV, so quoting has to be right."""
    dest = tmp_path / "b.parquet"
    ingest_rows_to_base(
        ["Note"], [['He said "hi"'], ["a,b"], ["line\nbreak"]], str(dest)
    )
    con = duckdb.connect()
    got = [r[1] for r in con.execute("SELECT * FROM read_parquet(?)", [str(dest)]).fetchall()]
    assert got == ['He said "hi"', "a,b", "line\nbreak"]


def test_the_temporary_csv_does_not_survive(tmp_path):
    ingest_rows_to_base(["A"], [["1"]], str(tmp_path / "b.parquet"))
    assert [f.name for f in tmp_path.iterdir() if f.suffix == ".csv"] == []
