"""Tests for the incremental delta cache in `base_reader`.

The cache holds ONE materialized `data` table per base file and walks it forward
as deltas arrive, instead of rebuilding a 100k-row table on every edit (~750 ms
measured). That makes it the highest-risk code on the read path: if it ever
serves a table that doesn't match the requested delta version, the grid shows
pre-edit data and the AI answers questions about it — a silently-wrong answer,
the P0 failure class.

So these tests are about the cache being WRONG, not about it being fast:
forward advance, undo (version going backwards), and an unbridgeable gap.
"""
import pytest

from app.ai.sheet_writes import compute_write
from app.ai.projection import get_base_projection
from app.files import base_reader
from app.files.base_reader import read_window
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
    src = tmp_path / "src.csv"
    src.write_text(CSV, encoding="utf-8")
    built = tmp_path / "built.parquet"
    info = ingest_csv_to_base(str(src), str(built))
    headers = [c["name"] for c in info["columns"]]
    store = get_base_file_store()
    monkeypatch.setattr(store, "root", str(tmp_path))
    url = store.put(str(built), f"{tmp_path.name}.parquet")
    base_reader._cache.clear()
    yield url, headers
    base_reader._cache.clear()


def delete_vendor(base, deltas, vendor, seq):
    """Compute a delete of one vendor, returned as an appended delta."""
    url, headers = base
    con, columns, _ = get_base_projection(url, headers, f"S{seq}", deltas)
    entries, _ = compute_write(con, columns, "delete_rows_where", {
        "column": "Vendor", "operator": "equals", "value": vendor,
    })
    return [{"seq": seq, "op": e["op"], "payload": e["payload"]} for e in entries]


def vendors(url, deltas):
    w = read_window(url, deltas, 0, 100)
    col = w["columns"].index("Vendor")
    return [r[col] for r in w["rows"]]


def test_forward_advance_reflects_the_new_delta(base):
    url, _ = base
    assert vendors(url, []) == ["Acme", "Globex", "Initech", "Hooli"]

    d1 = delete_vendor(base, [], "Globex", 1)
    # Same cached connection, walked forward — must NOT show pre-edit data.
    assert vendors(url, d1) == ["Acme", "Initech", "Hooli"]
    assert base_reader._cache[url][1] == 1


def test_successive_deltas_each_advance_by_one(base):
    url, _ = base
    d1 = delete_vendor(base, [], "Globex", 1)
    assert vendors(url, d1) == ["Acme", "Initech", "Hooli"]

    d2 = d1 + delete_vendor(base, d1, "Hooli", 2)
    assert vendors(url, d2) == ["Acme", "Initech"]
    assert base_reader._cache[url][1] == 2


def test_undo_rebuilds_instead_of_serving_the_advanced_table(base):
    """An undo DELETES the last batch from the log, so the version goes
    backwards. A forward-only replay cannot reproduce that state — the cache
    must rebuild, not serve the already-deleted rows as still deleted."""
    url, _ = base
    d1 = delete_vendor(base, [], "Globex", 1)
    d2 = d1 + delete_vendor(base, d1, "Hooli", 2)
    assert vendors(url, d2) == ["Acme", "Initech"]
    assert base_reader._cache[url][1] == 2

    # Undo the second batch: the log is back to [seq 1].
    assert vendors(url, d1) == ["Acme", "Initech", "Hooli"]
    assert base_reader._cache[url][1] == 1

    # Undo the first too: back to the untouched base.
    assert vendors(url, []) == ["Acme", "Globex", "Initech", "Hooli"]
    assert base_reader._cache[url][1] == 0


def test_a_gap_in_the_delta_list_rebuilds_rather_than_skipping(base):
    """If the caller hands us a list that doesn't bridge cached→requested, the
    missing changes must NOT be silently skipped."""
    url, _ = base
    d1 = delete_vendor(base, [], "Globex", 1)
    assert vendors(url, d1) == ["Acme", "Initech", "Hooli"]  # cache now at v1

    d2_only = delete_vendor(base, d1, "Hooli", 2)
    d3 = d2_only + delete_vendor(base, d1 + d2_only, "Acme", 3)
    # Cache is at v1; this list starts at seq 2 so it DOES bridge (2 == 1+1).
    assert vendors(url, d1 + d3) == ["Initech"]

    # Now a genuinely unbridgeable list: cache at v3, request v5 with only seq 5.
    base_reader._cache[url] = (base_reader._cache[url][0], 3)
    faked = [{"seq": 5, "op": "delete", "payload": {"rowids": [3]}}]
    # seq 5 alone cannot follow v3 — rebuild from base, applying only seq 5.
    assert vendors(url, faked) == ["Acme", "Globex", "Hooli"]
    assert base_reader._cache[url][1] == 5


def test_cache_holds_one_connection_per_base_file(base):
    url, _ = base
    d1 = delete_vendor(base, [], "Globex", 1)
    vendors(url, [])
    vendors(url, d1)
    vendors(url, [])
    assert len(base_reader._cache) == 1


def test_total_rows_tracks_the_requested_version(base):
    url, _ = base
    d1 = delete_vendor(base, [], "Globex", 1)
    assert read_window(url, d1, 0, 10)["total_rows"] == 3
    assert read_window(url, [], 0, 10)["total_rows"] == 4
    assert read_window(url, d1, 0, 10)["total_rows"] == 3
