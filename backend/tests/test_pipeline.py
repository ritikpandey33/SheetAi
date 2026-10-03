"""Pipelines: an incoming file lands in a target sheet, in the target's format.

What these tests pin down is the part that is easy to get subtly wrong:

  * the rows a preview counts are the rows that land — same statement, measured
  * a row that fails a blocking rule stays behind; a NULL is a failure, not a pass
  * a duplicate is skipped whether its twin is already in the target or earlier
    in the same file — and a blank key is never a duplicate
  * a landed run is one tiny delta that every replay site can read back: the AI
    projection, the grid reader and the export, cold and warm
  * NULL and '' survive landing as different things
"""
import os

import duckdb
import pytest

import app.ai.projection as P
import app.files.base_reader as R
import app.files.base_store as S
from app.ai.pipeline import (
    PipelineError,
    blocked_count,
    check_rules,
    landing_delta,
    landing_file_key,
    landing_rows,
    open_run_connection,
    plan_landing,
    write_landing_parquet,
)
from app.ai.projection import ROWID
from app.files.export import export_sheet
from app.files.ingest import ingest_rows_to_base


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A base-file store rooted in the test's temp dir, with clean caches."""
    st = S.LocalBaseFileStore(root=str(tmp_path / "store"))
    monkeypatch.setattr(S, "_store", st)
    P._base_cache.clear()
    R._cache.clear()
    yield st
    for entry, _version in P._base_cache.values():
        entry[0].close()
    for entry in R._cache.values():
        entry[0].close()
    P._base_cache.clear()
    R._cache.clear()


def make_base(store, tmp_path, key, headers, rows):
    tmp = str(tmp_path / f"{key}.parquet")
    ingest_rows_to_base(headers, rows, tmp)
    return store.put(tmp, f"{key}/base.parquet")


@pytest.fixture
def sheets(store, tmp_path):
    """A target with two rows already in it, and an incoming file of five."""
    target = make_base(store, tmp_path, "target",
                       ["Invoice No", "Supplier", "Amount"],
                       [["INV-1", "Acme", "100"], ["INV-2", "Globex", "250"]])
    staging = make_base(store, tmp_path, "staging",
                        ["inv", "vendor name", "total", "notes"],
                        [["INV-2", "Globex", "250", "resent"],       # already in target
                         ["INV-3", " Initech ", "90", ""],
                         ["INV-4", "Hooli", "", "no amount"],         # fails the rule
                         ["INV-3", "Initech", "90", "sent twice"],    # repeats row 2
                         ["", "Umbrella", "40", "no number"]])        # blank key
    return target, staging


MAPPING = {
    "Invoice No": 's."inv"',
    "Supplier": 'trim(s."vendor name")',
    "Amount": 's."total"',
}
RULE = {"id": "r1", "name": "Amount is present",
        "predicate_sql": 'TRY_CAST(s."total" AS DOUBLE) > 0'}


def run_con(sheets, staging_deltas=None, target_deltas=None):
    target, staging = sheets
    return open_run_connection(staging, staging_deltas or [], target, target_deltas or [])


def land(store, tmp_path, con, run_id="run1"):
    cols, rows = landing_rows(con)
    tmp = str(tmp_path / f"{run_id}.parquet")
    write_landing_parquet(cols, rows, tmp)
    url = store.put(tmp, landing_file_key(run_id, "target"))
    return {**landing_delta(url, len(rows), "march.csv"), "seq": 1}


# ── Rules ────────────────────────────────────────────────────────────────────

def test_a_blocking_rule_holds_back_exactly_the_rows_that_fail(sheets):
    con = run_con(sheets)
    results = check_rules(con, [RULE])
    assert results == [{"id": "r1", "name": "Amount is present",
                        "severity": "block", "failing": 1}]
    assert blocked_count(con) == 1


def test_a_blank_cell_fails_a_rule_rather_than_passing_it(sheets):
    """A blank is NULL, so `total > 0` is NULL for it — neither true nor false.
    Treating that as a pass would wave through the row the rule exists for."""
    con = run_con(sheets)
    assert con.execute(
        'SELECT "total" IS NULL FROM staging WHERE "inv" = \'INV-4\''
    ).fetchone()[0] is True
    assert check_rules(con, [RULE])[0]["failing"] == 1


def test_a_warning_rule_reports_but_does_not_hold(sheets):
    con = run_con(sheets)
    results = check_rules(con, [{**RULE, "severity": "warn"}])
    assert results[0]["failing"] == 1
    assert blocked_count(con) == 0


def test_a_rule_naming_a_missing_column_stops_the_run(sheets):
    """Next month's file renamed the column. Skipping the rule would land rows
    the user asked to have checked; the real database error is shown instead."""
    con = run_con(sheets)
    with pytest.raises(PipelineError) as e:
        check_rules(con, [{"name": "Has PO", "predicate_sql": 's."PO Number" <> \'\''}])
    assert "Has PO" in str(e.value) and "PO Number" in str(e.value)


# ── Planning ─────────────────────────────────────────────────────────────────

def test_the_plan_counts_every_row_once(sheets):
    con = run_con(sheets)
    check_rules(con, [RULE])
    plan = plan_landing(con, {"mapping": MAPPING, "dedupe_key": ["Invoice No"]})
    # 5 in: INV-4 held; INV-2 already in the target and the second INV-3 are
    # duplicates; INV-3 and the blank-key row land.
    assert (plan["routed"], plan["held"], plan["duplicates"], plan["landing"]) == (5, 1, 2, 2)
    assert plan["routed"] == plan["held"] + plan["duplicates"] + plan["landing"]


def test_landed_rows_are_in_the_targets_shape_with_new_rowids(sheets):
    con = run_con(sheets)
    check_rules(con, [RULE])
    plan_landing(con, {"mapping": MAPPING, "dedupe_key": ["Invoice No"]})
    cols, rows = landing_rows(con)
    assert cols == [ROWID, "Invoice No", "Supplier", "Amount"]
    assert rows == [(3, "INV-3", "Initech", "90"), (4, None, "Umbrella", "40")]


def test_a_blank_key_is_never_a_duplicate(sheets):
    """Two rows with no invoice number are two rows, not one."""
    con = run_con(sheets)
    con.execute("INSERT INTO staging VALUES (99, NULL, 'Wonka', '5', '')")
    plan_landing(con, {"mapping": MAPPING, "dedupe_key": ["Invoice No"]})
    blank = [r for r in landing_rows(con)[1] if r[1] is None]
    assert len(blank) == 2


def test_without_a_key_nothing_is_treated_as_a_duplicate(sheets):
    con = run_con(sheets)
    plan = plan_landing(con, {"mapping": MAPPING})
    assert (plan["duplicates"], plan["landing"]) == (0, 5)


def test_routing_sends_only_matching_rows(sheets):
    con = run_con(sheets)
    plan = plan_landing(con, {
        "mapping": MAPPING,
        "route_where": 'TRY_CAST(s."total" AS DOUBLE) >= 90',
    })
    assert plan["routed"] == 3
    assert {r[1] for r in landing_rows(con)[1]} == {"INV-2", "INV-3"}


def test_columns_match_by_name_when_no_mapping_is_given(store, tmp_path):
    target = make_base(store, tmp_path, "t2", ["Supplier", "Amount"], [])
    staging = make_base(store, tmp_path, "s2", [" supplier ", "AMOUNT", "extra"],
                        [["Acme", "10", "x"]])
    con = open_run_connection(staging, [], target, [])
    plan = plan_landing(con, {})
    assert plan["landing"] == 1 and plan["columns_empty"] == []
    assert landing_rows(con)[1] == [(1, "Acme", "10")]


def test_an_explicit_mapping_overrides_name_matching_without_replacing_it(store, tmp_path):
    """The user should only have to describe the columns whose names differ."""
    target = make_base(store, tmp_path, "t4", ["Supplier", "Amount", "Currency"], [])
    staging = make_base(store, tmp_path, "s4", ["vendor", "Amount"], [["Acme", "10"]])
    con = open_run_connection(staging, [], target, [])
    plan = plan_landing(con, {"mapping": {"Supplier": 's."vendor"'}})
    assert plan["columns_empty"] == ["Currency"]
    assert landing_rows(con)[1] == [(1, "Acme", "10", None)]


def test_no_matching_columns_is_an_error_not_a_landing_of_blanks(store, tmp_path):
    target = make_base(store, tmp_path, "t3", ["Supplier"], [])
    staging = make_base(store, tmp_path, "s3", ["vendor"], [["Acme"]])
    con = open_run_connection(staging, [], target, [])
    with pytest.raises(PipelineError, match="column mapping"):
        plan_landing(con, {})


def test_a_mapping_onto_a_column_the_target_lacks_is_refused(sheets):
    con = run_con(sheets)
    with pytest.raises(PipelineError, match="Currency"):
        plan_landing(con, {"mapping": {"Currency": "'INR'"}})


def test_a_mapping_that_reads_a_missing_column_reports_the_real_error(sheets):
    con = run_con(sheets)
    with pytest.raises(PipelineError) as e:
        plan_landing(con, {"mapping": {"Supplier": 's."vendor"'}})
    assert "vendor" in str(e.value)


def test_staging_reflects_its_own_cleaning_steps(sheets):
    """Steps are `sql` deltas on the staging sheet and name `base_raw`; the run
    connection has to replay them before staging is renamed."""
    step = {"op": "sql", "seq": 1,
            "payload": {"sql": 'UPDATE base_raw SET "total" = \'75\' WHERE "inv" = \'INV-4\''}}
    con = run_con(sheets, staging_deltas=[step])
    assert check_rules(con, [RULE])[0]["failing"] == 0


def test_mapping_sql_cannot_reach_the_filesystem(sheets, tmp_path):
    secret = tmp_path / "secret.csv"
    secret.write_text("a\n1\n")
    con = run_con(sheets)
    path = str(secret).replace("\\", "/")
    with pytest.raises(PipelineError):
        plan_landing(con, {"mapping": {
            "Supplier": f"(SELECT a FROM read_csv('{path}') LIMIT 1)"}})


# ── Landing: the delta every replay site must be able to read ────────────────

def target_rows(con):
    return con.execute(
        f'SELECT "{ROWID}", "Invoice No", "Supplier", "Amount" FROM base_raw ORDER BY "{ROWID}"'
    ).fetchall()


EXPECTED = [(1, "INV-1", "Acme", "100"), (2, "INV-2", "Globex", "250"),
            (3, "INV-3", "Initech", "90"), (4, None, "Umbrella", "40")]


def landed(store, tmp_path, sheets):
    con = run_con(sheets)
    check_rules(con, [RULE])
    plan_landing(con, {"mapping": MAPPING, "dedupe_key": ["Invoice No"]})
    delta = land(store, tmp_path, con)
    con.close()
    return delta


def test_null_and_empty_string_survive_landing_as_different_things(tmp_path):
    dest = str(tmp_path / "x.parquet")
    write_landing_parquet([ROWID, "a"], [(1, None), (2, ""), (3, 'say "hi", ok')], dest)
    got = duckdb.connect().execute(
        "SELECT * FROM read_parquet('" + dest.replace("\\", "/") + "') ORDER BY 1"
    ).fetchall()
    assert got == [(1, None), (2, ""), (3, 'say "hi", ok')]


def test_the_ai_projection_replays_a_landing(store, tmp_path, sheets):
    delta = landed(store, tmp_path, sheets)
    con, _columns, _meta = P.get_base_projection(sheets[0], [], "target", [delta])
    assert target_rows(con) == EXPECTED


def test_a_warm_projection_rebuilds_rather_than_reading_a_file_it_cannot_reach(
        store, tmp_path, sheets):
    """The cached connection is locked out of the filesystem. Walking it
    forward over an `insert_file` would fail, so it must rebuild."""
    con0, *_ = P.get_base_projection(sheets[0], [], "target", [])
    assert len(target_rows(con0)) == 2
    delta = landed(store, tmp_path, sheets)
    con1, *_ = P.get_base_projection(sheets[0], [], "target", [delta])
    assert target_rows(con1) == EXPECTED


def test_the_grid_reader_replays_a_landing_cold_and_warm(store, tmp_path, sheets):
    assert R.read_window(sheets[0], [], 0, 50)["total_rows"] == 2      # warm it
    delta = landed(store, tmp_path, sheets)
    window = R.read_window(sheets[0], [delta], 0, 50)
    assert window["total_rows"] == 4 and window["rowids"] == [1, 2, 3, 4]
    R.evict(sheets[0])
    assert R.read_window(sheets[0], [delta], 0, 50)["rows"][2] == ["INV-3", "Initech", "90"]


def test_export_includes_landed_rows(store, tmp_path, sheets):
    delta = landed(store, tmp_path, sheets)
    out = export_sheet(sheets[0], [delta], "csv", out_dir=str(tmp_path))
    text = open(out, encoding="utf-8").read()
    assert "INV-3,Initech,90" in text and "Umbrella" in text


def test_dropping_the_delta_is_the_undo(store, tmp_path, sheets):
    delta = landed(store, tmp_path, sheets)
    P.get_base_projection(sheets[0], [], "target", [delta])
    con, *_ = P.get_base_projection(sheets[0], [], "target", [])
    assert len(target_rows(con)) == 2


def test_a_second_run_dedupes_against_what_the_first_landed(store, tmp_path, sheets):
    delta = landed(store, tmp_path, sheets)
    con = run_con(sheets, target_deltas=[delta])
    check_rules(con, [RULE])
    plan = plan_landing(con, {"mapping": MAPPING, "dedupe_key": ["Invoice No"]})
    # Same file again: INV-3 is now in the target too. Only the blank-key row,
    # which can never be recognised as a duplicate, lands a second time.
    assert plan["landing"] == 1
    assert landing_rows(con)[1][0][0] == 5          # rowids continue from the max


def test_a_missing_landing_file_fails_loudly(store, tmp_path, sheets):
    """Skipping it would return a sheet that has silently lost a delivery."""
    delta = landed(store, tmp_path, sheets)
    os.remove(store.readable_path(delta["payload"]["url"]))
    with pytest.raises(Exception):
        P.get_base_projection(sheets[0], [], "target", [delta])


# ── Held-row decisions and the run page (2026-10-04) ─────────────────────────
#
# Staging rowids are 1-based in file order: INV-2=1, INV-3=2, INV-4=3 (held),
# INV-3 again=4, blank key=5.

from app.ai.pipeline import fix_value_sql, kept_sources, release_rows, run_detail  # noqa: E402

TARGET = {"mapping": MAPPING, "dedupe_key": ["Invoice No"]}


def test_a_held_row_names_the_rule_and_the_cell_it_read(sheets):
    con = run_con(sheets)
    check_rules(con, [{**RULE, "text": "amount must be above zero"}])
    plan_landing(con, TARGET)
    d = run_detail(con, TARGET, [{**RULE, "text": "amount must be above zero"}])
    assert [h["values"]["Invoice No"] for h in d["held"]] == ["INV-4"]
    failed = d["held"][0]["failed"]
    assert failed[0]["text"] == "amount must be above zero"
    assert failed[0]["columns"] == ["Amount"]          # staging "total" -> target "Amount"
    # Plain copies can be edited; the trimmed Supplier column is computed.
    assert d["editable"] == {"Invoice No": "inv", "Amount": "total"}
    assert [r["values"]["Invoice No"] for r in d["duplicates"]] == ["INV-2", "INV-3"]


def test_add_anyway_lets_a_held_row_through(sheets):
    con = run_con(sheets)
    check_rules(con, [RULE])
    release_rows(con, [3])
    plan = plan_landing(con, TARGET)
    assert plan["held"] == 0
    assert "INV-4" in [r[1] for r in landing_rows(con)[1]]


def test_left_out_rows_are_neither_held_nor_added(sheets):
    con = run_con(sheets)
    check_rules(con, [RULE])
    plan = plan_landing(con, TARGET, left_out=[3, 2])
    # Leaving out the first INV-3 lets its repeat (row 4) through: it is no
    # longer a duplicate of anything. Plus the blank-key row.
    assert (plan["held"], plan["left_out"], plan["landing"]) == (0, 2, 2)
    assert plan["routed"] == plan["held"] + plan["left_out"] + plan["duplicates"] + plan["landing"]


def test_a_second_landing_adds_only_the_fixed_row(store, tmp_path, sheets):
    # First landing: the two rows that passed. INV-4 is held.
    con = run_con(sheets)
    check_rules(con, [RULE])
    plan_landing(con, TARGET)
    first = kept_sources(con)
    assert first == [2, 5]
    delta = land(store, tmp_path, con)

    # INV-4 is fixed, the run is measured again against the target as it now is.
    fix = {"op": "sql", "payload": {"sql": fix_value_sql("total", 3, "75")}}
    con = run_con(sheets, staging_deltas=[fix], target_deltas=[delta])
    check_rules(con, [RULE])
    plan = plan_landing(con, TARGET, already_added=first)
    assert (plan["landing"], plan["already_added"], plan["held"]) == (1, 2, 0)
    assert [r[1] for r in landing_rows(con)[1]] == ["INV-4"]


def test_a_fix_is_an_ordinary_change_to_the_incoming_file(sheets):
    fix = {"op": "sql", "payload": {"sql": fix_value_sql("total", 3, "75")}}
    con = run_con(sheets, staging_deltas=[fix])
    check_rules(con, [RULE])
    plan = plan_landing(con, TARGET)
    assert plan["held"] == 0
    assert "INV-4" in [r[1] for r in landing_rows(con)[1]]


def test_fix_value_sql_quotes_and_blanks():
    assert fix_value_sql('we"ird', 7, "O'Brien") == (
        'UPDATE base_raw SET "we""ird" = \'O\'\'Brien\' WHERE "__rowid" = 7'
    )
    assert fix_value_sql("x", 1, "  ").endswith("= NULL WHERE \"__rowid\" = 1")
