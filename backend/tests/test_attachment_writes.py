"""A write that reads an attached table must replay everywhere the log is read.

The AI projection loaded attachments; the grid reader and the export did not.
So "fill Country from my vendor list" worked in the AI's view, then the grid
and the export for that sheet failed with `Table vendors does not exist`
(problems/2026-10-01-02, reproduced 2026-10-01). These pin all three sites,
and the guard that stops the attachment being deleted out from under them.
"""
import pytest

import app.ai.projection as P
import app.files.base_reader as R
import app.files.base_store as S
from app.files.attachments import deltas_reading_table
from app.files.export import export_sheet
from app.files.ingest import ingest_rows_to_base

SQL = ('UPDATE base_raw SET "Country" = v."country" FROM vendors v '
       'WHERE v."name" = base_raw."Vendor"')


@pytest.fixture
def sheet(tmp_path, monkeypatch):
    st = S.LocalBaseFileStore(root=str(tmp_path / "store"))
    monkeypatch.setattr(S, "_store", st)
    P._base_cache.clear()
    R._cache.clear()

    def make(key, headers, rows):
        t = str(tmp_path / f"{key}.parquet")
        ingest_rows_to_base(headers, rows, t)
        return st.put(t, f"{key}/b.parquet")

    url = make("sheet", ["Vendor", "Country"], [["Acme", ""], ["Globex", ""]])
    vend = make("vend", ["name", "country"], [["Acme", "US"], ["Globex", "UK"]])
    att = [{"table_name": "vendors", "base_file_url": vend, "original_filename": "vendors.csv"}]
    yield url, att, [{"seq": 1, "op": "sql", "payload": {"sql": SQL}}]
    for entry in R._cache.values():
        entry[0].close()
    for entry, _v in P._base_cache.values():
        entry[0].close()
    R._cache.clear()
    P._base_cache.clear()


def test_the_grid_shows_a_value_filled_from_an_attachment(sheet):
    url, att, deltas = sheet
    assert R.read_window(url, deltas, 0, 10, att)["rows"] == [["Acme", "US"], ["Globex", "UK"]]


def test_the_grid_rebuilds_when_an_attachment_is_added_to_a_cached_sheet(sheet):
    url, att, _deltas = sheet
    R.read_window(url, [], 0, 10)                       # cached with no attachments
    window = R.read_window(url, [{"seq": 1, "op": "sql", "payload": {"sql": SQL}}], 0, 10, att)
    assert window["rows"][0] == ["Acme", "US"]


def test_the_export_includes_a_value_filled_from_an_attachment(sheet, tmp_path):
    url, att, deltas = sheet
    out = export_sheet(url, deltas, "csv", out_dir=str(tmp_path), attachments=att)
    assert "Acme,US" in open(out, encoding="utf-8").read()


@pytest.mark.parametrize("sql,uses", [
    (SQL, True),
    ('UPDATE base_raw SET "Country" = (SELECT country FROM "vendors" LIMIT 1)', True),
    ('UPDATE base_raw SET "Country" = \'US\'', False),
    ('UPDATE base_raw SET "Country" = "vendors_2"."x" FROM vendors_2', False),
])
def test_an_attachment_a_change_reads_from_is_detected(sql, uses):
    deltas = [{"op": "sql", "payload": {"sql": sql}}]
    assert bool(deltas_reading_table(deltas, "vendors")) is uses
