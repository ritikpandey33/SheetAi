"""
Workflows: replay a cleaning session on next month's file.

WHY THIS IS ALMOST FREE
-----------------------
Because of D22, every data change in this product is already a SQL statement
stored verbatim in the delta log (`{op: "sql", payload: {sql}}`). A workflow is
therefore not a new concept — it is that ordered list of statements, saved under
a name and replayed against a different sheet's `base_raw`.

Nothing here re-implements writing. It reuses `validate_sql` for the guard and
appends ordinary deltas, so a workflow run is undoable exactly like any other
batch, and a step inside one has the same guarantees as a step typed by hand.

WHY PREFLIGHT EXECUTES INSTEAD OF INSPECTING
--------------------------------------------
The obvious design is to parse each statement, work out which columns it needs,
and compare that against the target sheet. That is a heuristic, and it is wrong
in the ways that matter: a subquery, a computed alias or a renamed column all
defeat it quietly.

So preflight does what the write path already does — it RUNS every step inside a
transaction and rolls back. That gives the exact row count per step and the real
database error when a column is missing, and it accounts for the fact that steps
are *cumulative*: step 2 runs against the result of step 1, so any check that
looks at them independently is describing a state that will never exist.

This is the same principle as `count_write_sql`, and it exists for the same
reason: a preview that merely RESEMBLES the commit will eventually disagree
with it.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from app.ai.projection import UnsafeSQLError, is_write_sql, validate_sql

# Every column name in generated SQL is double-quoted — real headers carry dots,
# spaces and brackets (`Pos.No.`, `Qty (kg)`), so quoting is not optional. That
# makes quoted identifiers a good enough signal for DESCRIBING what a workflow
# touches. It is never used to decide whether a run is safe; preflight does that
# by executing.
_QUOTED = re.compile(r'"((?:[^"]|"")+)"')


def columns_referenced(sql: str) -> set[str]:
    """Column names a statement mentions, for display only."""
    return {m.group(1).replace('""', '"') for m in _QUOTED.finditer(sql or "")}


def steps_from_deltas(deltas: list[dict]) -> list[dict]:
    """A sheet's history -> replayable steps, oldest first.

    Only `op == "sql"` entries are taken. Manual cell edits are addressed by
    `__rowid` and are meaningless against a different file — replaying "set row
    4172 to 'Acme'" on next month's export would corrupt an unrelated row.
    """
    steps: list[dict] = []
    for d in sorted(deltas or [], key=lambda x: int(x.get("seq", 0))):
        if d.get("op") != "sql":
            continue
        sql = (d.get("payload") or {}).get("sql")
        if not sql:
            continue
        steps.append({
            "sql": sql,
            "purpose": d.get("summary") or "change",
            "columns": sorted(columns_referenced(sql)),
        })
    return steps


def describe(steps: list[dict]) -> dict:
    """What a workflow needs, in the user's terms."""
    needed: set[str] = set()
    for s in steps:
        needed |= set(s.get("columns") or [])
    return {"step_count": len(steps), "columns_required": sorted(needed)}


class WorkflowError(ValueError):
    """The workflow cannot be run against this sheet."""


def preflight(con, steps: list[dict]) -> dict:
    """Run every step in a transaction, collect counts, roll back.

    Returns {"steps": [...], "ok": bool, "total_rows": int}. A step that fails
    stops the run: steps are cumulative, so everything after a failure would be
    measured against a state that will never exist.
    """
    if not steps:
        raise WorkflowError("this workflow has no steps")

    results: list[dict] = []
    ok = True
    con.execute("BEGIN TRANSACTION")
    try:
        for i, step in enumerate(steps):
            try:
                # allow_write=True permits SELECT as well, so a read-only
                # statement would sail through and report its result row as a
                # row count. A workflow step must CHANGE something.
                if not is_write_sql(step["sql"]):
                    raise UnsafeSQLError(
                        "a workflow step must change data (UPDATE / DELETE / "
                        "INSERT / ALTER), not read it"
                    )
                text = validate_sql(step["sql"], allow_write=True)
            except UnsafeSQLError as e:
                results.append({"index": i, "purpose": step.get("purpose", ""),
                                "sql": step["sql"], "ok": False, "error": str(e)})
                ok = False
                break
            try:
                row = con.execute(text).fetchone()
                # UPDATE/DELETE/INSERT return a count; ALTER returns nothing, and
                # reporting 0 for a dropped column reads as "nothing happened".
                results.append({
                    "index": i,
                    "purpose": step.get("purpose", ""),
                    "sql": step["sql"],
                    "ok": True,
                    "rows_affected": int(row[0]) if row else 1,
                    "is_schema_change": not row,
                })
            except Exception as e:                       # noqa: BLE001
                # The real database error, not a guess. A missing column reads
                # as `Referenced column "Qty" not found` — which is exactly what
                # the user needs to see when this month's export renamed it.
                results.append({"index": i, "purpose": step.get("purpose", ""),
                                "sql": step["sql"], "ok": False,
                                "error": str(e).split("\n")[0][:300]})
                ok = False
                break
    finally:
        # ALWAYS. The projection is a long-lived cached connection shared with
        # the live grid; leaving a workflow's changes applied here would make
        # every later read wrong without anything being committed.
        con.execute("ROLLBACK")

    return {
        "ok": ok,
        "steps": results,
        "total_rows": sum(r.get("rows_affected", 0) for r in results if r.get("ok")),
    }


def deltas_from_steps(steps: list[dict], report: dict) -> list[dict]:
    """Delta entries for an approved run — one per step, all in one batch.

    Built from the PREFLIGHT report rather than from the steps directly, so the
    summary carries the count that was actually measured. One batch means one
    undo: a half-applied workflow is not a state anyone should have to reason
    about.
    """
    entries = []
    for r in report["steps"]:
        if not r.get("ok"):
            continue
        n = r.get("rows_affected", 0)
        detail = "schema change" if r.get("is_schema_change") else f"{n} row(s)"
        entries.append({
            "op": "sql",
            "payload": {"sql": r["sql"]},
            "summary": f"{r.get('purpose') or 'change'} - {detail}",
        })
    return entries
