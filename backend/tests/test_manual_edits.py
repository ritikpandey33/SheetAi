"""Tests for manual keystroke edits → deltas (`set_cells_by_rowid`).

The risk this action carries is different from the AI write actions: the CLIENT
supplies the row identity, so the tests below are written around what happens
when the client is *wrong* — a stale rowid after a delete, a column that no
longer exists — plus the ordinary batching behaviour.

A manual edit that silently lands on the wrong row would be the P0 failure class
(a confidently-wrong write), so "stale rowid is skipped and reported" matters
more here than the happy path.
"""
import pytest

from app.ai.projection import get_base_projection
from app.ai.sheet_writes import WriteError, compute_write
from app.files.base_store import get_base_file_store
from app.files.ingest import ingest_csv_to_base

CSV = """Vendor,Qty,Country
Acme,10,India
Globex,20,USA
Initech,30,India
Hooli,40,UK
"""


@pytest.fixture
def base(tmp_path, monkeypatch):
    """A tiny ingested base file, published through the real store so the URL is
    the same shape the app uses. __rowid is 1..4 in file order."""
    src = tmp_path / "src.csv"
    src.write_text(CSV, encoding="utf-8")
    built = tmp_path / "built.parquet"
    info = ingest_csv_to_base(str(src), str(built))
    headers = [c["name"] for c in info["columns"]]

    store = get_base_file_store()
    monkeypatch.setattr(store, "root", str(tmp_path))
    # tmp_path is unique per test, so the key — and therefore the projection
    # cache entry — can't be shared between tests pointing at different files.
    url = store.put(str(built), f"{tmp_path.name}.parquet")
    return url, headers


def project(base, deltas):
    url, headers = base
    return get_base_projection(url, headers, "Sheet1", deltas)


def as_deltas(*groups, seq_start=1):
    """Entries from compute_write → the shape the delta log hands back (`seq`
    numbered in append order), so replay is exercised exactly as in production.

    `seq_start` lets a caller append after deltas it built by hand (a SQL write,
    say), keeping the sequence contiguous — a gap would force a full rebuild
    instead of the forward walk under test."""
    out = []
    for entries in groups:
        for e in entries:
            out.append({
                "seq": seq_start + len(out),
                "op": e["op"],
                "payload": e["payload"],
            })
    return out


def read_col(con, column):
    return [r[0] for r in con.execute(
        f'SELECT "{column}" FROM _rows ORDER BY "__rowid"'
    ).fetchall()]


# ── The ordinary path ────────────────────────────────────────────────────────

def test_edits_group_into_one_delta_per_column(base):
    con, columns, _ = project(base, [])
    entries, count = compute_write(con, columns, "set_cells_by_rowid", {
        "edits": [
            {"rowid": 1, "column": "Vendor", "value": "Acme Corp"},
            {"rowid": 2, "column": "Vendor", "value": "Globex Inc"},
            {"rowid": 1, "column": "Country", "value": "Nepal"},
        ]
    })
    assert count == 3
    # Two columns touched → two deltas, not three (one per cell).
    assert len(entries) == 2
    by_col = {e["payload"]["column"]: e["payload"] for e in entries}
    assert by_col["Vendor"]["values"] == ["Acme Corp", "Globex Inc"]
    assert by_col["Country"]["values"] == ["Nepal"]


def test_edit_is_visible_after_replay(base):
    con, columns, _ = project(base, [])
    entries, _ = compute_write(con, columns, "set_cells_by_rowid", {
        "edits": [{"rowid": 3, "column": "Qty", "value": "999"}]
    })
    con2, _cols, _ = project(base, as_deltas(entries))
    assert read_col(con2, "Qty") == [10.0, 20.0, 999.0, 40.0]


def test_repeated_edits_to_one_cell_keep_the_last(base):
    con, columns, _ = project(base, [])
    entries, count = compute_write(con, columns, "set_cells_by_rowid", {
        "edits": [
            {"rowid": 1, "column": "Vendor", "value": "first"},
            {"rowid": 1, "column": "Vendor", "value": "second"},
            {"rowid": 1, "column": "Vendor", "value": "final"},
        ]
    })
    assert count == 1
    assert entries[0]["payload"]["values"] == ["final"]


def test_clearing_a_cell_writes_empty_not_null(base):
    con, columns, _ = project(base, [])
    entries, count = compute_write(con, columns, "set_cells_by_rowid", {
        "edits": [{"rowid": 2, "column": "Country", "value": None}]
    })
    assert count == 1
    assert entries[0]["payload"]["values"] == [""]


def test_empty_edit_list_is_a_no_op_not_an_error(base):
    con, columns, _ = project(base, [])
    entries, count = compute_write(con, columns, "set_cells_by_rowid", {"edits": []})
    assert (entries, count) == ([], 0)


# ── The client-is-wrong path (what actually protects the data) ───────────────

def test_stale_rowid_is_skipped_not_applied_to_another_row(base):
    """A row deleted underneath the client's window must NOT cause the edit to
    slide onto a different row. It is dropped and counted."""
    deltas = [{
        "seq": 1, "op": "sql",
        "payload": {"sql": """DELETE FROM base_raw WHERE "Vendor" = 'Globex'"""},
    }]

    con2, cols2, _ = project(base, deltas)
    entries, count = compute_write(con2, cols2, "set_cells_by_rowid", {
        "edits": [
            {"rowid": 2, "column": "Vendor", "value": "GHOST"},   # deleted row
            {"rowid": 3, "column": "Vendor", "value": "Initech2"},
        ]
    })
    assert count == 1
    assert entries[0]["payload"]["rowids"] == [3]
    assert "1 skipped" in entries[0]["summary"]

    con3, _c, _ = project(base, deltas + as_deltas(entries, seq_start=2))
    assert read_col(con3, "Vendor") == ["Acme", "Initech2", "Hooli"]


def test_all_rows_stale_fails_loudly(base):
    con, columns, _ = project(base, [])
    with pytest.raises(WriteError, match="no longer exist"):
        compute_write(con, columns, "set_cells_by_rowid", {
            "edits": [{"rowid": 9999, "column": "Vendor", "value": "x"}]
        })


def test_unknown_column_is_rejected(base):
    con, columns, _ = project(base, [])
    with pytest.raises(WriteError, match="column not found"):
        compute_write(con, columns, "set_cells_by_rowid", {
            "edits": [{"rowid": 1, "column": "NoSuchColumn", "value": "x"}]
        })


def test_missing_rowid_is_rejected(base):
    con, columns, _ = project(base, [])
    with pytest.raises(WriteError, match="valid rowid"):
        compute_write(con, columns, "set_cells_by_rowid", {
            "edits": [{"column": "Vendor", "value": "x"}]
        })


def test_edit_survives_a_column_rename_by_new_name(base):
    """Deltas name columns by header. After a rename the client sends the NEW
    header (it repaints first), which must resolve."""
    con, columns, _ = project(base, [])
    ren, _ = compute_write(con, columns, "rename_header", {"index": 2, "value": "Nation"})
    deltas = as_deltas(ren)

    con2, cols2, _ = project(base, deltas)
    entries, count = compute_write(con2, cols2, "set_cells_by_rowid", {
        "edits": [{"rowid": 4, "column": "Nation", "value": "Wales"}]
    })
    assert count == 1
    con3, _c, _ = project(base, as_deltas(ren, entries))
    assert read_col(con3, "Nation") == ["India", "USA", "India", "Wales"]
