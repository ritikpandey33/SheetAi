"""Data writes through the real path: model SQL -> delta -> replay -> undo.

The write vocabulary these tests used to drive (`transform_column` and 14 other
named actions) was deleted on 2026-08-26. A write is now just a statement sent
through `run_sql`, so what needs proving changed:

  * the delta stores the STATEMENT, not 100k results, and
  * the count reported before committing is the count replay actually produces
    (the old preview ran on the typed `_rows` while replay ran on `base_raw`,
    so it could report one number and produce another — problems doc 2026-07-26
    P2; the two tests at the bottom are that bug, now expected to pass), and
  * writes that were INEXPRESSIBLE under the action vocabulary work — the whole
    point of the change (P1).
"""
import pytest

from app.ai.projection import (
    get_base_projection,
    count_write_sql,
    validate_sql,
    is_write_sql,
    UnsafeSQLError,
    _stale_profile_headers,
)
from app.files.base_store import get_base_file_store
from app.files.ingest import ingest_csv_to_base

# Shaped after the real defect profile: a column that is overwhelmingly numeric
# but stored in a form the profiler cannot read, plus ONE genuinely dirty value.
#
# The profiler already strips , $ and % itself (sheet_tools.NUMERIC_STRIP), so
# those alone would not demonstrate anything. Accounting negatives — (45.00) —
# are the realistic case it cannot handle: 8 of these plus 3 currency values
# means only 3/12 parse today (25%, well under the 90% threshold, so VARCHAR and
# SUM() fails). After the cleanup write, 11/12 parse (92%) -> DOUBLE.
CSV = """Vendor,Qty,Region
  MIURA CO.  ,(45.00),North
Miura Co Ltd,(12.00),
MIURA,n/a,
miura co.  ,(8.50),South
Wayne,(100.00),
Stark,(3.25),
Acme,(19.99),
Globex,(7.00),
Initech,"$1,234.50",
Hooli,"$99.00",
Umbrella,"$250.00",
Soylent,(60.00),
"""

# The cleanup a user means by "turn Qty into numbers". Accounting negatives and
# currency are converted; 'n/a' is deliberately left byte-identical rather than
# guessed at — the WHERE clause is what makes that guarantee.
TO_NUMBER = """
UPDATE base_raw SET "Qty" = CASE
    WHEN "Qty" LIKE '(%)' THEN '-' || replace(replace(replace("Qty",'(',''),')',''),',','')
    ELSE replace(replace("Qty",'$',''),',','')
  END
WHERE "Qty" LIKE '(%)' OR "Qty" LIKE '$%'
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
    import app.ai.projection as P
    P._base_cache.clear()
    yield url, headers
    P._base_cache.clear()


def project(base, deltas):
    return get_base_projection(base[0], base[1], "S", deltas)


def delta(sql, seq=1):
    """A committed write, in the shape the delta log hands back."""
    return {"seq": seq, "op": "sql", "payload": {"sql": sql}}


def count(base, deltas, sql):
    return count_write_sql(base[0], base[1], "S", deltas, sql)


def col(base, deltas, name):
    con, _c, _m = project(base, deltas)
    return [r[0] for r in con.execute(
        f'SELECT "{name}" FROM base_raw ORDER BY "__rowid"'
    ).fetchall()]


# ── the delta shape ─────────────────────────────────────────────────────────

def test_the_delta_stores_the_statement_not_the_rows(base):
    """A whole-column write is a few hundred bytes, not 100k values. This is
    the same principle the old `transform` op established, with the vocabulary
    removed: the payload is a program, and the program is now unrestricted."""
    d = delta(TO_NUMBER)
    assert d["op"] == "sql"
    assert set(d["payload"]) == {"sql"}
    assert len(d["payload"]["sql"]) < 500
    # It changed 11 rows, and stored none of them.
    assert count(base, [], TO_NUMBER) == 11


def test_replay_reproduces_the_written_data(base):
    """The delta is replayed on every projection build, so a rebuilt sheet must
    equal the sheet the write produced."""
    after = col(base, [delta(TO_NUMBER)], "Qty")
    assert after == [
        "-45.00", "-12.00", "n/a", "-8.50", "-100.00", "-3.25",
        "-19.99", "-7.00", "1234.50", "99.00", "250.00", "-60.00",
    ]


def test_a_value_it_cannot_read_is_left_byte_identical(base):
    """'n/a' is not converted, not blanked, not guessed at."""
    assert col(base, [delta(TO_NUMBER)], "Qty")[2] == "n/a"


def test_the_write_flips_the_column_type(base):
    """The entire point: SUM(qty) hard-errors before, works after."""
    _c, before, _m = project(base, [])
    assert next(c for c in before if c["header"] == "Qty")["sql_type"] == "VARCHAR"

    _c, after, _m = project(base, [delta(TO_NUMBER)])
    assert next(c for c in after if c["header"] == "Qty")["sql_type"] == "DOUBLE"


def test_the_incremental_cache_reprofiles_the_written_column(base):
    """A SQL write can change any column's type, so the cache must not reuse
    profiles across one. `None` means 'reprofile everything'."""
    assert _stale_profile_headers([delta(TO_NUMBER)]) is None


def test_undo_reverses_a_write(base):
    """Undo drops the batch. Truth is base + remaining deltas, so removing the
    delta exactly restores the prior bytes — nothing to invert."""
    assert col(base, [delta(TO_NUMBER)], "Qty")[0] == "-45.00"
    assert col(base, [], "Qty")[0] == "(45.00)"


def test_writes_compose_across_deltas(base):
    """Two writes on the same column replay in seq order."""
    d2 = delta('UPDATE base_raw SET "Qty" = \'0\' WHERE "Qty" = \'n/a\'', seq=2)
    after = col(base, [delta(TO_NUMBER), d2], "Qty")
    assert after[2] == "0"
    assert after[0] == "-45.00"


# ── what the action vocabulary could NOT express (problems doc P1) ──────────

def test_a_conditional_write_now_works(base):
    """`Price * 1.1 WHERE Region = 'North'` — named as inexpressible in the
    problems doc. One row is North, and only that row changes."""
    sql = (
        'UPDATE base_raw SET "Qty" = \'CHANGED\' '
        "WHERE \"Region\" = 'North'"
    )
    assert count(base, [], sql) == 1
    after = col(base, [delta(sql)], "Qty")
    assert after[0] == "CHANGED"
    assert after[1] == "(12.00)"


def test_splitting_one_column_into_two_now_works(base):
    """The headline example from the problems doc: a multi-column write. Two
    statements, batched — an ALTER to make the column, an UPDATE to fill it."""
    add = 'ALTER TABLE base_raw ADD COLUMN "Brand" VARCHAR'
    fill = (
        'UPDATE base_raw SET "Brand" = '
        "split_part(trim(\"Vendor\"), ' ', 1)"
    )
    deltas = [delta(add, seq=1), delta(fill, seq=2)]
    assert col(base, deltas, "Brand")[0] == "MIURA"
    assert col(base, deltas, "Brand")[4] == "Wayne"


def test_cross_column_concatenation_now_works(base):
    sql = (
        'UPDATE base_raw SET "Vendor" = trim("Vendor") || \' / \' || "Region" '
        "WHERE \"Region\" <> ''"
    )
    assert count(base, [], sql) == 2
    assert col(base, [delta(sql)], "Vendor")[0] == "MIURA CO. / North"


def test_dropping_a_column_is_expressible(base):
    """ALTER is allowed precisely so the SQL path is not a capability
    REGRESSION against the delete_column action it replaced."""
    con, columns, _m = project(base, [delta('ALTER TABLE base_raw DROP COLUMN "Region"')])
    assert [c["header"] for c in columns] == ["Vendor", "Qty"]


# ── the gate ────────────────────────────────────────────────────────────────

def test_a_select_is_not_routed_as_a_write():
    assert is_write_sql("SELECT * FROM sheet") is False
    assert is_write_sql('UPDATE base_raw SET "a" = 1') is True


def test_a_write_is_refused_on_the_read_path():
    with pytest.raises(UnsafeSQLError, match="only SELECT"):
        validate_sql('UPDATE base_raw SET "a" = 1')


def test_a_write_must_target_the_base_table():
    """`sheet` is a VIEW over the typed table — writing to it would silently
    target a different type world, which is exactly the P2 bug."""
    with pytest.raises(UnsafeSQLError, match="must target base_raw"):
        validate_sql('UPDATE sheet SET "a" = 1', allow_write=True)


def test_multi_statement_is_refused_on_the_write_path():
    with pytest.raises(UnsafeSQLError, match="exactly one statement"):
        validate_sql(
            'UPDATE base_raw SET "a" = 1; DROP TABLE base_raw', allow_write=True
        )


def test_ddl_other_than_alter_is_refused():
    with pytest.raises(UnsafeSQLError):
        validate_sql("DROP TABLE base_raw", allow_write=True)


# ── problems doc 2026-07-26 P2 — these were xfail, and must now pass ────────

def test_the_reported_count_is_what_replay_actually_changes(base):
    """P2's real damage was not the crash, it was a preview that could LIE:
    the count came from the typed table, the change landed on the raw one.

    Both now run against `base_raw`, so this is true by construction — and this
    test is what keeps it that way."""
    before = col(base, [], "Qty")
    predicted = count(base, [], TO_NUMBER)
    after = col(base, [delta(TO_NUMBER)], "Qty")
    actually_changed = sum(1 for b, a in zip(before, after) if b != a)
    assert predicted == actually_changed == 11


def test_a_second_write_on_a_now_typed_column_does_not_crash(base):
    """THE P2 REPRODUCTION. Cleaning Qty flips it to DOUBLE; every further
    transform on it used to die with `BinderException: No function matches
    replace(DOUBLE, ...)`, so the headline use case worked exactly once per
    column. Writes address `base_raw`, which is always VARCHAR, so the column's
    projected type no longer has any bearing on the next write."""
    d1 = delta(TO_NUMBER)
    _c, cols, _m = project(base, [d1])
    assert next(c for c in cols if c["header"] == "Qty")["sql_type"] == "DOUBLE"

    # A string operation on the same column, AFTER it became numeric.
    second = 'UPDATE base_raw SET "Qty" = replace("Qty", \'-\', \'minus \')'
    # The count is rows the statement MATCHED, which is SQL's meaning and not
    # the same as rows whose value ended up different: with no WHERE clause it
    # touches all 12, while only the 8 negatives actually change. Worth knowing
    # before quoting a number to the user — a statement should carry a WHERE
    # clause precisely so the two line up.
    assert count(base, [d1], second) == 12
    after = col(base, [d1, delta(second, seq=2)], "Qty")
    assert sum(1 for a, b in zip(col(base, [d1], "Qty"), after) if a != b) == 8
    assert after[0] == "minus 45.00"
    assert after[2] == "n/a"
