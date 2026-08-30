"""Workflows: replay a cleaning session on next month's file.

A workflow is the SQL statements from a sheet's delta log, saved and replayed.
That much is easy. What these tests cover is the part that isn't:

  * next month's export renamed a column, so the workflow must fail VISIBLY at
    the preview rather than halfway through the data
  * steps are cumulative — step 2 runs on the result of step 1 — so any preview
    that checks them independently describes a state that never exists
  * preflight must leave the shared projection connection untouched, because
    the live grid reads from it
"""
import pytest

import app.ai.projection as P
from app.ai.projection import _connect_rw, _lit, ROWID
from app.ai.workflows import (
    WorkflowError,
    columns_referenced,
    deltas_from_steps,
    describe,
    preflight,
    steps_from_deltas,
)
from app.files.ingest import ingest_rows_to_base


@pytest.fixture
def con(tmp_path):
    """A connection holding a small `base_raw`, like a real projection."""
    dest = str(tmp_path / "b.parquet")
    ingest_rows_to_base(
        ["Vendor", "Qty", "Country"],
        [["  Acme ", "10", "usa"], ["Globex", "20", "USA"], ["Initech", "", "uk"]],
        dest,
    )
    c = _connect_rw()
    c.execute(f"CREATE TABLE base_raw AS SELECT * FROM read_parquet({_lit(dest)})")
    yield c
    c.close()


def sql_delta(sql, seq, summary="change"):
    return {"op": "sql", "seq": seq, "payload": {"sql": sql}, "summary": summary}


def rows(con):
    return con.execute(f'SELECT "Vendor", "Qty", "Country" FROM base_raw ORDER BY "{ROWID}"').fetchall()


# ── Building a workflow from history ─────────────────────────────────────────

def test_steps_come_out_in_execution_order():
    deltas = [
        sql_delta("UPDATE base_raw SET \"Qty\" = '0'", 3),
        sql_delta("UPDATE base_raw SET \"Vendor\" = trim(\"Vendor\")", 1),
        sql_delta("DELETE FROM base_raw WHERE \"Qty\" = ''", 2),
    ]
    steps = steps_from_deltas(deltas)
    assert [s["purpose"] for s in steps] == ["change", "change", "change"]
    assert "trim" in steps[0]["sql"]          # seq 1 first, not list order
    assert "DELETE" in steps[1]["sql"]


def test_manual_cell_edits_are_not_replayable():
    """A manual edit is addressed by __rowid. Replaying "set row 4172" against
    a different file would corrupt an unrelated row, so those are excluded."""
    deltas = [
        {"op": "update", "seq": 1, "payload": {"rowid": 4172, "values": {"Vendor": "x"}}},
        sql_delta('UPDATE base_raw SET "Vendor" = trim("Vendor")', 2),
    ]
    steps = steps_from_deltas(deltas)
    assert len(steps) == 1
    assert "trim" in steps[0]["sql"]


def test_a_workflow_declares_the_columns_it_needs():
    steps = steps_from_deltas([
        sql_delta('UPDATE base_raw SET "Qty" = trim("Qty") WHERE "Maker Code" <> \'\'', 1)
    ])
    assert set(steps[0]["columns"]) == {"Qty", "Maker Code"}
    assert describe(steps)["columns_required"] == ["Maker Code", "Qty"]


def test_column_names_with_quotes_survive():
    assert columns_referenced('UPDATE t SET "He said ""hi""" = 1') == {'He said "hi"'}


# ── Preflight ────────────────────────────────────────────────────────────────

def test_preflight_reports_real_counts(con):
    steps = steps_from_deltas([
        sql_delta('UPDATE base_raw SET "Vendor" = trim("Vendor")', 1, "trim vendor"),
        sql_delta('DELETE FROM base_raw WHERE "Qty" IS NULL OR "Qty" = \'\'',
                  2, "drop blank qty"),
    ])
    report = preflight(con, steps)
    assert report["ok"]
    assert [s["rows_affected"] for s in report["steps"]] == [3, 1]
    assert report["steps"][0]["purpose"] == "trim vendor"


def test_an_empty_cell_is_null_not_an_empty_string(con):
    """Found by the test above, which expected 1 row and got 0.

    A blank cell arrives as NULL in base_raw, so `WHERE "Qty" = ''` matches
    nothing on a sheet full of blanks. Pinned because it is a whole CLASS of
    silently-wrong SQL: the query succeeds, reports zero, and the user is told
    there is nothing to fix. The model prompt now warns about it explicitly.
    """
    assert con.execute(
        """SELECT COUNT(*) FROM base_raw WHERE "Qty" = ''"""
    ).fetchone()[0] == 0
    assert con.execute(
        'SELECT COUNT(*) FROM base_raw WHERE "Qty" IS NULL'
    ).fetchone()[0] == 1


def test_preflight_changes_nothing(con):
    """The projection connection is SHARED with the live grid. A preflight that
    left its changes applied would make every later read wrong, with nothing
    committed to explain it."""
    before = rows(con)
    preflight(con, steps_from_deltas([
        sql_delta("DELETE FROM base_raw", 1),
    ]))
    assert rows(con) == before


def test_a_missing_column_fails_at_the_preview_with_the_real_error(con):
    """THE case a workflow exists to survive: next month's export renamed a
    column. It must fail here, not halfway through the data."""
    report = preflight(con, steps_from_deltas([
        sql_delta('UPDATE base_raw SET "Vendor" = trim("Vendor")', 1, "trim"),
        sql_delta('UPDATE base_raw SET "Nonexistent" = \'x\'', 2, "set missing"),
    ]))
    assert not report["ok"]
    assert report["steps"][0]["ok"]                    # the first one was fine
    assert not report["steps"][1]["ok"]
    assert "Nonexistent" in report["steps"][1]["error"]


def test_a_failed_step_stops_the_ones_after_it(con):
    """Steps are cumulative. Measuring step 3 after step 2 failed would report
    a count for a state that will never exist."""
    report = preflight(con, steps_from_deltas([
        sql_delta('UPDATE base_raw SET "Nope" = 1', 1),
        sql_delta('UPDATE base_raw SET "Vendor" = trim("Vendor")', 2),
    ]))
    assert not report["ok"]
    assert len(report["steps"]) == 1                   # never reached step 2


def test_counts_are_cumulative_not_independent(con):
    """Step 2 runs on the RESULT of step 1. Here the delete only matches
    because the update ran first — a preview that ran them separately would
    report 0."""
    report = preflight(con, steps_from_deltas([
        sql_delta("UPDATE base_raw SET \"Country\" = upper(\"Country\")", 1),
        sql_delta("DELETE FROM base_raw WHERE \"Country\" = 'UK'", 2),
    ]))
    assert report["ok"]
    assert report["steps"][1]["rows_affected"] == 1    # 'uk' -> 'UK' -> matched


def test_a_read_only_step_is_rejected(con):
    """Workflow steps change data. A SELECT smuggled in would silently do
    nothing and report a count that means something else."""
    report = preflight(con, [{"sql": "SELECT 1", "purpose": "sneaky"}])
    assert not report["ok"]
    assert "error" in report["steps"][0]


def test_a_step_targeting_another_table_is_rejected(con):
    """Writes are pinned to base_raw. An attachment must not be editable by a
    workflow any more than by the model."""
    report = preflight(con, [{"sql": "UPDATE vendors SET x = 1", "purpose": "bad"}])
    assert not report["ok"]


def test_an_empty_workflow_is_an_error(con):
    with pytest.raises(WorkflowError):
        preflight(con, [])


def test_schema_changes_are_not_reported_as_row_counts(con):
    """ALTER returns no count. Reporting 0 reads as "nothing happened"; a
    dropped column is very much something happening."""
    report = preflight(con, steps_from_deltas([
        sql_delta('ALTER TABLE base_raw DROP COLUMN "Country"', 1, "drop country"),
    ]))
    assert report["ok"]
    assert report["steps"][0]["is_schema_change"]


# ── Turning an approved run into deltas ──────────────────────────────────────

def test_deltas_carry_the_measured_count(con):
    steps = steps_from_deltas([
        sql_delta('UPDATE base_raw SET "Vendor" = trim("Vendor")', 1, "trim vendor"),
    ])
    report = preflight(con, steps)
    entries = deltas_from_steps(steps, report)
    assert len(entries) == 1
    assert entries[0]["op"] == "sql"
    assert "3 row(s)" in entries[0]["summary"]
    assert entries[0]["payload"]["sql"] == steps[0]["sql"]


def test_failed_steps_never_become_deltas(con):
    steps = steps_from_deltas([
        sql_delta('UPDATE base_raw SET "Vendor" = trim("Vendor")', 1),
        sql_delta('UPDATE base_raw SET "Nope" = 1', 2),
    ])
    report = preflight(con, steps)
    entries = deltas_from_steps(steps, report)
    assert len(entries) == 1                            # only the one that ran
