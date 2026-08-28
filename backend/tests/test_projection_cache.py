"""Tests for the incremental projection cache.

`get_base_projection` now caches ONE connection per base file and walks it
forward as deltas arrive, reusing column profiles a write cannot have changed.
Profiling is 70-90% of a rebuild (measured: 1.15 s cold / 2.71 s post-delta on a
100k-row file), so this is the difference between a write costing the next AI
turn ~5 s and ~0.3 s.

It is also the most dangerous kind of optimization: every bug here shows up as
the model answering questions about data that is subtly out of date, or typed
differently than it would have been — a silently-wrong answer, the P0 class.

So the governing assertion in this file is **equivalence**: an ADVANCED
projection must be indistinguishable from a FRESHLY BUILT one, for every kind of
delta. Anything that can't meet that must fall back to a rebuild.
"""
import pytest

from app.ai import projection as P
from app.ai.projection import get_base_projection
from app.ai.sheet_writes import compute_write
from app.files.base_store import get_base_file_store
from app.files.ingest import ingest_csv_to_base

# Qty is deliberately dirty: two non-numeric values out of six, which is under
# the 90% threshold, so the column types as VARCHAR. Deleting those rows must be
# able to flip it to DOUBLE — the case that forbids reusing profiles across a
# row-set change.
CSV = """Vendor,Qty,Country,Code
Acme,10,India,007
Globex,20,USA,012
Initech,n/a,India,033
Hooli,40,UK,041
Umbrella,pending,USA,055
Stark,60,India,066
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
    P._base_cache.clear()
    yield url, headers
    P._base_cache.clear()


def fresh(base, deltas):
    """A projection built from scratch — the reference behaviour."""
    P._base_cache.clear()
    return get_base_projection(base[0], base[1], "S", deltas)


def warm(base, steps):
    """Walk the cache forward through each cumulative delta list in `steps`."""
    out = None
    for deltas in steps:
        out = get_base_projection(base[0], base[1], "S", deltas)
    return out


def write(base, deltas, action, params, seq_start):
    con, columns, _ = get_base_projection(base[0], base[1], "S", deltas)
    entries, _ = compute_write(con, columns, action, params)
    return [
        {"seq": seq_start + i, "op": e["op"], "payload": e["payload"]}
        for i, e in enumerate(entries)
    ]


def sql_write(sql, seq_start):
    """A model-written write, as it is now stored: the STATEMENT is the delta.

    No projection needed to build it — that is the point. The old helper had to
    resolve matching rowids up front; a SQL delta carries its own predicate.
    """
    return [{"seq": seq_start, "op": "sql", "payload": {"sql": sql}}]


def cached_seq(base):
    """Delta version of the cached projection. The cache stores
    (attachment fingerprint, seq); only the seq matters here."""
    return P._base_cache[base[0]][1][1]


def shape(result):
    """Everything observable about a projection: the column profiles the model
    is shown, and the actual typed rows every query reads."""
    con, columns, meta = result
    rows = con.execute('SELECT * FROM _rows ORDER BY "__rowid"').fetchall()
    names = [d[0] for d in con.execute("SELECT * FROM _rows LIMIT 0").description]
    return (
        [{k: v for k, v in c.items()} for c in columns],
        names,
        rows,
        meta["data_rows"],
    )


def assert_equivalent(base, deltas, steps):
    """The core invariant: advanced == rebuilt."""
    advanced = shape(warm(base, steps))
    reference = shape(fresh(base, deltas))
    assert advanced[1] == reference[1], "typed column names differ"
    assert advanced[0] == reference[0], "column profiles differ"
    assert advanced[2] == reference[2], "row contents differ"
    assert advanced[3] == reference[3], "row count differs"


# ── equivalence, per delta kind ─────────────────────────────────────────────

def test_drop_column(base):
    d1 = sql_write('ALTER TABLE base_raw DROP COLUMN "Country"', 1)
    assert_equivalent(base, d1, [[], d1])


def test_rename_column_renames_the_sql_name_too(base):
    """The bug this caught: a reused profile kept the OLD sql_name, so the same
    sheet had different column names depending on whether the cache was warm."""
    d1 = sql_write('ALTER TABLE base_raw RENAME COLUMN "Country" TO "Nation"', 1)
    assert_equivalent(base, d1, [[], d1])
    _con, columns, _ = warm(base, [[], d1])
    # Since 2026-08-26 the SQL name IS the column name — one name for reads and
    # writes — so a rename must move both, and they cannot drift apart.
    assert columns[2]["sql_name"] == "Nation"
    assert columns[2]["header"] == "Nation"


def test_update_one_column(base):
    d1 = sql_write(
        'UPDATE base_raw SET "Vendor" = \'REDACTED\' WHERE "Country" = \'India\'', 1)
    assert_equivalent(base, d1, [[], d1])


def test_row_delete_can_flip_a_column_type_and_must_not_reuse_profiles(base):
    """Qty is VARCHAR only because of two dirty rows. Delete them and it becomes
    numeric. A cache that reused profiles across a row change would keep it
    VARCHAR and SUM(qty) would hard-error — the exact scar this guards."""
    before = fresh(base, [])[1]
    assert next(c for c in before if c["header"] == "Qty")["sql_type"] == "VARCHAR"

    d1 = sql_write('DELETE FROM base_raw WHERE "Qty" = \'n/a\'', 1)
    d2 = d1 + sql_write('DELETE FROM base_raw WHERE "Qty" = \'pending\'', 2)

    assert_equivalent(base, d2, [[], d1, d2])
    after = warm(base, [[], d1, d2])[1]
    assert next(c for c in after if c["header"] == "Qty")["sql_type"] == "DOUBLE"


def test_append_rows(base):
    d1 = write(base, [], "append_rows", {"rows": [["Wayne", "70", "UK", "077"]]}, 1)
    assert_equivalent(base, d1, [[], d1])


def test_leading_zero_column_stays_text_through_an_advance(base):
    """"007" is an identifier, not 7. The leading-zero veto must survive a
    reused profile just as it survives a fresh one."""
    d1 = sql_write('ALTER TABLE base_raw DROP COLUMN "Country"', 1)
    _con, columns, _ = warm(base, [[], d1])
    assert next(c for c in columns if c["header"] == "Code")["sql_type"] == "VARCHAR"


def test_a_long_chain_of_mixed_writes_stays_equivalent(base):
    d1 = sql_write('ALTER TABLE base_raw RENAME COLUMN "Vendor" TO "Supplier"', 1)
    d2 = d1 + sql_write(
        'UPDATE base_raw SET "Supplier" = \'US-VENDOR\' WHERE "Country" = \'USA\'', 2)
    d3 = d2 + sql_write('ALTER TABLE base_raw DROP COLUMN "Code"', 3)
    d4 = d3 + sql_write('DELETE FROM base_raw WHERE "Country" = \'UK\'', 4)
    assert_equivalent(base, d4, [[], d1, d2, d3, d4])


# ── the fallbacks ───────────────────────────────────────────────────────────

def test_undo_rebuilds_rather_than_serving_the_advanced_projection(base):
    """Undo DELETES the last batch; the version goes backwards and a forward
    walk cannot reproduce it."""
    d1 = sql_write('ALTER TABLE base_raw DROP COLUMN "Country"', 1)
    warm(base, [[], d1])
    assert cached_seq(base) == 1

    _con, columns, _ = get_base_projection(base[0], base[1], "S", [])
    assert [c["header"] for c in columns] == ["Vendor", "Qty", "Country", "Code"]
    assert cached_seq(base) == 0


def test_an_unbridgeable_gap_rebuilds(base):
    d1 = sql_write('ALTER TABLE base_raw DROP COLUMN "Country"', 1)
    warm(base, [[], d1])
    # Cache at v1; a list whose oldest seq is 5 cannot follow it.
    faked = [{"seq": 5, "op": "drop_column", "payload": {"column": "Code"}}]
    _con, columns, _ = get_base_projection(base[0], base[1], "S", faked)
    # Rebuilt from base with only seq 5 applied: Country is back, Code is gone.
    assert [c["header"] for c in columns] == ["Vendor", "Qty", "Country"]


def test_unknown_delta_ops_force_a_full_reprofile(base):
    assert P._stale_profile_headers([{"op": "something_new", "payload": {}}]) is None


def test_row_ops_invalidate_every_profile(base):
    assert P._stale_profile_headers([{"op": "delete", "payload": {"rowids": [1]}}]) is None
    assert P._stale_profile_headers([{"op": "insert", "payload": {}}]) is None


def test_column_ops_invalidate_only_what_they_touch(base):
    assert P._stale_profile_headers(
        [{"op": "update", "payload": {"column": "Qty", "rowids": [1]}}]
    ) == {"Qty"}
    assert P._stale_profile_headers(
        [{"op": "drop_column", "payload": {"column": "Qty"}}]
    ) == set()
    assert P._stale_profile_headers(
        [{"op": "rename_column", "payload": {"from": "Qty", "to": "Amount"}}]
    ) == set()


def test_chained_renames_resolve_to_the_final_name(base):
    assert P._rename_map([
        {"op": "rename_column", "payload": {"from": "A", "to": "B"}},
        {"op": "rename_column", "payload": {"from": "B", "to": "C"}},
    ]) == {"A": "C"}


def test_cache_holds_one_entry_per_base_file(base):
    d1 = sql_write('ALTER TABLE base_raw DROP COLUMN "Country"', 1)
    warm(base, [[], d1])
    get_base_projection(base[0], base[1], "S", [])
    get_base_projection(base[0], base[1], "S", d1)
    assert len(P._base_cache) == 1
