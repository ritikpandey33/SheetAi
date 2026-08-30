"""Reading .xlsx server-side.

Real spreadsheets misreport their own shape in two independent ways, and each
one breaks a different reader. Measured 2026-08-29 on `Capital_spares (14).xlsx`,
which declares `<dimension ref="A1:Q48">` while its cells reach row 90 across 17
columns, with a lone `1.24` revision tag sitting above the real headers:

    DuckDB read_xlsx          89 x 1     WRONG - infers WIDTH from row 1
    openpyxl read_only=True   48 x 17    WRONG - believes the DIMENSION record
    openpyxl read_only=False  90 x 17    right, 15.3s on 1.2M cells
    SheetJS + manual !ref     90 x 17    right, 14.0s on 1.2M cells
    calamine (Rust)           90 x 17    right, 1.1s on 1.2M cells

Both shapes are reproduced below with hand-built files, and each was re-checked
against the reader it actually breaks — a regression test that every reader
passes is not testing anything.

So these tests are mostly about VALUES, not parsing: the reader replaced a
two-step browser pipeline, and both had to produce byte-identical base files.
A value bug here does not crash — it silently rewrites the user's data.
"""
import datetime as dt

import pytest

from app.files.ingest import _rows_as_cell_data, _xlsx_value


# ── Value formatting: what the old browser+server pipeline produced ──────────

@pytest.mark.parametrize(
    "value, expected",
    [
        # Excel stores integers as doubles. `str(10.0)` is "10.0", which put a
        # spurious decimal on every whole number in a real file.
        (10.0, "10"),
        (0.0, "0"),
        (-24.0, "-24"),
        (1.24, "1.24"),
        (10, "10"),
        # Leading-zero identifiers are the reason nothing is retyped at ingest.
        ("007", "007"),
        ("  padded  ", "padded"),
        ("", ""),
        (None, ""),
        (True, "True"),
    ],
)
def test_values_match_the_pipeline_they_replaced(value, expected):
    assert _xlsx_value(value) == expected


def test_a_date_only_cell_does_not_become_the_day_before():
    """Excel serial dates carry float drift — 23:59:59.998 of the previous day
    is a real value for what the user typed as a date. Rounding to the nearest
    minute first is what stops the whole column shifting back one day."""
    drifted = dt.datetime(2026, 1, 4, 23, 59, 59, 998000)
    assert _xlsx_value(drifted) == "2026-01-05"


def test_a_datetime_keeps_its_time():
    assert _xlsx_value(dt.datetime(2026, 1, 5, 14, 30)) == "2026-01-05 14:30"


def test_a_plain_date_has_no_time():
    assert _xlsx_value(dt.date(2026, 1, 5)) == "2026-01-05"


def test_midnight_is_a_date_not_a_timestamp():
    """00:00 is what a date-only cell looks like after parsing; printing
    "2026-01-05 00:00" would make every date in the sheet look like a
    timestamp."""
    assert _xlsx_value(dt.datetime(2026, 1, 5, 0, 0)) == "2026-01-05"


def test_a_huge_float_is_not_mangled_into_an_int():
    """Past 2^53 the int conversion is lossy, so the guard has to stop."""
    big = 1e300
    assert _xlsx_value(big) == str(big)


# ── Header detection reuses ONE rule ─────────────────────────────────────────

def test_the_header_shim_feeds_the_existing_detector():
    """`detect_header_row` already exists in two places that must agree
    (backend + univerAdapter.ts). This shim exists so the xlsx path reuses it
    rather than becoming a third copy keyed off a different data shape."""
    from app.ai.sheet_tools import detect_header_row

    # The real shape that broke this before: a lone revision tag above the
    # actual headers. Row 0 must NOT win.
    rows = [
        ["1.24", "", "", "", "", ""],
        ["PartNumber", "AltPartNumber", "PartDesc", "Qty", "Unit", "Maker"],
        ["cc171", "x", "y", "1", "PCS", "YANMAR"],
    ]
    assert detect_header_row(_rows_as_cell_data(rows)) == 1


def test_the_shim_drops_empty_cells_like_the_browser_did():
    rows = [["a", "", "c"], ["", "", ""]]
    data = _rows_as_cell_data(rows)
    assert data["0"] == {"0": {"v": "a"}, "2": {"v": "c"}}
    assert "1" not in data          # an all-empty row contributes nothing


def test_the_shim_only_looks_at_the_first_rows():
    """detect_header_row only reads 5 rows; materialising more of a 100k-row
    sheet to hand it would be pure waste."""
    rows = [["x"] for _ in range(1000)]
    assert len(_rows_as_cell_data(rows)) <= 5


# ── End to end, including the file shape that broke every other reader ──────

def _minimal_xlsx(path, rows, declared_dim):
    """A valid .xlsx whose <dimension> can be made to LIE.

    Hand-built because no writer will produce a wrong dimension on purpose —
    and that is precisely the shape a real customer file had. Without this the
    test suite cannot express the bug at all.
    """
    import zipfile

    def col(i):
        s = ""
        i += 1
        while i:
            i, r = divmod(i - 1, 26)
            s = chr(65 + r) + s
        return s

    body = []
    for r, row in enumerate(rows, start=1):
        cells = "".join(
            f'<c r="{col(c)}{r}" t="inlineStr"><is><t>{v}</t></is></c>'
            for c, v in enumerate(row) if v != ""
        )
        body.append(f'<row r="{r}">{cells}</row>')

    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<dimension ref="{declared_dim}"/><sheetData>{"".join(body)}</sheetData></worksheet>'
    )
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '</Types>')
        z.writestr("_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>')
        z.writestr("xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    return str(path)


def test_a_lying_dimension_record_does_not_truncate_the_sheet(tmp_path):
    """Shape 1: the file understates its own extent.

    A real customer file declared `A1:Q48` while its cells reached row 90.
    openpyxl's fast mode returns 48 rows for it, silently. (DuckDB happens to
    survive this one — it is shape 2 below that defeats it.)
    """
    rows = [["Vendor", "Qty"]] + [[f"v{i}", str(i)] for i in range(1, 41)]
    path = _minimal_xlsx(tmp_path / "liar.xlsx", rows, declared_dim="A1:B5")

    from app.files.ingest import xlsx_to_rows

    headers, body = xlsx_to_rows(path)
    assert headers == ["Vendor", "Qty"]
    assert len(body) == 40, "rows beyond the declared dimension were dropped"
    assert body[-1] == ["v40", "40"]


def test_a_revision_tag_above_the_headers_is_not_mistaken_for_them(tmp_path):
    """Shape 2: a lone tag above the real headers — and the one that defeats
    DuckDB.

    Verified against this exact synthetic file: `read_xlsx(header=true)`
    returns **3 rows x 1 column named '1.24'**, because it takes the sheet's
    WIDTH from row 1. Three of the four columns are gone, with no error. We
    return 2 rows x 4 columns with the right headers.
    """
    rows = [
        ["1.24", "", "", ""],
        ["PartNumber", "PartDesc", "Qty", "Maker"],
        ["cc171", "Bonded Stator", "10", "YANMAR"],
    ]
    path = _minimal_xlsx(tmp_path / "rev.xlsx", rows, declared_dim="A1:D3")

    from app.files.ingest import xlsx_to_rows

    headers, body = xlsx_to_rows(path)
    assert headers == ["PartNumber", "PartDesc", "Qty", "Maker"]
    assert body == [["cc171", "Bonded Stator", "10", "YANMAR"]]


def test_ingest_produces_a_base_file_with_a_rowid(tmp_path):
    import duckdb

    from app.files.ingest import ROWID, ingest_xlsx_to_base

    rows = [["Vendor", "Qty"], ["Acme", "10"], ["Globex", "20"]]
    src = _minimal_xlsx(tmp_path / "s.xlsx", rows, declared_dim="A1:B3")
    dest = str(tmp_path / "s.parquet")

    info = ingest_xlsx_to_base(src, dest)
    assert info["row_count"] == 2
    assert [c["name"] for c in info["columns"]] == ["Vendor", "Qty"]

    con = duckdb.connect()
    out = con.execute(
        f"SELECT {ROWID}, \"Vendor\", \"Qty\" FROM read_parquet('{dest}') ORDER BY {ROWID}"
    ).fetchall()
    con.close()
    assert out == [(1, "Acme", "10"), (2, "Globex", "20")]


def test_an_unreadable_file_fails_loudly(tmp_path):
    """A confusing error beats a sheet that silently imports as empty."""
    from app.files.ingest import ingest_xlsx_to_base

    bad = tmp_path / "not.xlsx"
    bad.write_text("this is not a workbook", encoding="utf-8")
    with pytest.raises(Exception):
        ingest_xlsx_to_base(str(bad), str(tmp_path / "out.parquet"))


# ── Multi-sheet workbooks ────────────────────────────────────────────────────

def _multi_xlsx(path, tabs):
    """A workbook with several named tabs. `tabs` maps name -> rows."""
    import zipfile

    def col(i):
        s = ""
        i += 1
        while i:
            i, r = divmod(i - 1, 26)
            s = chr(65 + r) + s
        return s

    sheet_xml = {}
    for idx, (name, rows) in enumerate(tabs.items(), start=1):
        body = []
        for r, row in enumerate(rows, start=1):
            cells = "".join(
                f'<c r="{col(c)}{r}" t="inlineStr"><is><t>{v}</t></is></c>'
                for c, v in enumerate(row) if v != ""
            )
            body.append(f'<row r="{r}">{cells}</row>')
        sheet_xml[idx] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(body)}</sheetData></worksheet>'
        )

    names = list(tabs)
    with zipfile.ZipFile(path, "w") as z:
        overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.worksheet+xml"/>'
            for i in sheet_xml
        )
        z.writestr("[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            + overrides + '</Types>')
        z.writestr("_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>')
        sheets = "".join(
            f'<sheet name="{n}" sheetId="{i}" r:id="rId{i}"/>'
            for i, n in enumerate(names, start=1)
        )
        z.writestr("xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{sheets}</sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(
                f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/'
                f'officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{i}.xml"/>' for i in sheet_xml
            ) + '</Relationships>')
        for i, xml in sheet_xml.items():
            z.writestr(f"xl/worksheets/sheet{i}.xml", xml)
    return str(path)


def test_every_populated_tab_is_imported(tmp_path):
    """A workbook is usually SEVERAL tables. A real upload carried SPARES,
    COMPONENTS and JOBS; importing only the first silently discarded two
    thirds of it, and the user found out by asking the AI where the rest had
    gone."""
    from app.files.ingest import xlsx_sheets

    path = _multi_xlsx(tmp_path / "wb.xlsx", {
        "SPARES": [["PartNumber", "Qty"], ["KX1", "4"], ["KX2", "9"]],
        "COMPONENTS": [["ComponentName"], ["Turbocharger"]],
        "JOBS": [["ActivityName", "Interval"], ["Inspect", "6m"]],
    })
    sheets = xlsx_sheets(path)
    assert [name for name, _, _ in sheets] == ["SPARES", "COMPONENTS", "JOBS"]
    assert sheets[0][1] == ["PartNumber", "Qty"]
    assert len(sheets[0][2]) == 2
    assert sheets[2][1] == ["ActivityName", "Interval"]


def test_blank_tabs_are_skipped(tmp_path):
    """A cover page or a leftover Sheet3 is not a table anyone wants in their
    project."""
    from app.files.ingest import xlsx_sheets

    path = _multi_xlsx(tmp_path / "wb.xlsx", {
        "Data": [["A"], ["1"]],
        "Sheet3": [["", ""], ["", ""]],
    })
    assert [n for n, _, _ in xlsx_sheets(path)] == ["Data"]


def test_single_table_helper_still_returns_the_first_tab(tmp_path):
    from app.files.ingest import xlsx_to_rows

    path = _multi_xlsx(tmp_path / "wb.xlsx", {
        "First": [["A"], ["1"]],
        "Second": [["B"], ["2"]],
    })
    headers, rows = xlsx_to_rows(path)
    assert headers == ["A"] and rows == [["1"]]
