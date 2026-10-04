"""
Running a pipeline workflow: a file arrives, is staged, checked, and landed.

The pure half lives in `app/ai/pipeline.py`. This module is the half that owns
rows and files: it stages the upload as a hidden sheet, replays the workflow's
steps onto it, asks the pipeline what would land, and commits that as one delta
per target.

A RUN IS TWO MOVES, LIKE EVERY OTHER WRITE HERE
-----------------------------------------------
`process` measures; `land` commits. Between them the run sits at `ready` with
the exact counts — in, held by each rule, skipped as duplicates, landing — and
nothing has touched a target. A workflow with `auto_land` does both in one
request, but through the same two functions, so the automatic path cannot drift
from the reviewed one.

Landing re-measures instead of trusting the stored report: the target may have
changed since, and a duplicate check against yesterday's rows is not a check.
"""
import asyncio
import logging
import os
import shutil
import uuid
from datetime import datetime
from uuid import UUID

from fastapi import (
    APIRouter, BackgroundTasks, Depends, File as FastAPIFile, HTTPException, UploadFile,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import Literal, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import pipeline as pl
from app.ai import workflows as wf
from app.api.auth import get_current_user
from app.api.workflows import _workflow_or_404
from app.db.cleanup import purge_sheets, release_base_file
from app.db.delta_log import append_deltas, get_deltas, last_batch, revert_last_batch
from app.db.models import InboundMessage, Sheet, User, Workflow, WorkflowRun
from app.db.session import get_db
from app.files.attachments import get_sheet_attachments
from app.files.base_store import get_base_file_store
from app.files.export import FORMATS, ExportError, export_sheet, safe_filename
from app.files.base_sheet import base_from_rows
from app.files.extract import UNVERIFIED, ExtractionError, extract_rows
from app.files.ingest import base_file_key, ingest_csv_to_base, ingest_xlsx_to_base
from app.files.parsers import parse_file_bytes_to_markdown

logger = logging.getLogger(__name__)

# Run-level endpoints (`/api/workflow-runs/...`).
router = APIRouter()
# Workflow-level ones (`/api/workflows/{id}/runs`), mounted beside the
# workflows router. Kept here so everything about a run is in one file.
workflow_router = APIRouter()

_READERS = {"csv": ingest_csv_to_base, "xlsx": ingest_xlsx_to_base, "xls": ingest_xlsx_to_base}
# Read by a parser and then a model, into the target's columns.
_DOCUMENTS = {"pdf", "png", "jpg", "jpeg", "webp"}

# Added to every run whose staged file came from a document. Not stored on the
# workflow: it is not the user's rule, and it must not be possible to delete.
_VERIFIED_RULE = {
    "id": "_verified",
    "name": "Every value was found in the document",
    "text": "every value read from a document must appear in that document",
    "predicate_sql": f's."{UNVERIFIED}" IS NULL',
    "severity": "block",
}
_WORK_DIR = "uploads"

# Statuses in which rows from this run are sitting in a target sheet.
_LANDED = ("landed", "needs_review")


# ── Views ────────────────────────────────────────────────────────────────────

def _run_view(run: WorkflowRun, **extra) -> dict:
    return {
        "id": str(run.id),
        "workflow_id": str(run.workflow_id),
        "status": run.status,
        "source_filename": run.source_filename,
        "staging_sheet_id": str(run.staging_sheet_id) if run.staging_sheet_id else None,
        "report": run.report or {},
        "landed": run.landed or [],
        "error": run.error,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "inbound_message_id": (
            str(run.inbound_message_id) if run.inbound_message_id else None
        ),
        **extra,
    }


async def _run_or_404(run_id: UUID, user: User, db: AsyncSession) -> WorkflowRun:
    run = (
        await db.execute(
            select(WorkflowRun).where(
                WorkflowRun.id == run_id, WorkflowRun.user_id == user.id
            )
        )
    ).scalars().first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


async def _own_sheet(db: AsyncSession, user: User, sheet_id) -> Sheet | None:
    try:
        sid = sheet_id if isinstance(sheet_id, uuid.UUID) else uuid.UUID(str(sheet_id))
    except (ValueError, TypeError):
        return None
    return (
        await db.execute(select(Sheet).where(Sheet.id == sid, Sheet.user_id == user.id))
    ).scalars().first()


async def _staging_or_fail(db: AsyncSession, user: User, run: WorkflowRun) -> Sheet:
    staging = await _own_sheet(db, user, run.staging_sheet_id)
    if staging is None or not staging.base_file_url:
        raise HTTPException(
            status_code=410,
            detail="This run's incoming file is no longer stored. Run the file again.",
        )
    return staging


# ── Staging ──────────────────────────────────────────────────────────────────

async def _stage_upload(
    db: AsyncSession, user: User, workflow: Workflow, src_path: str, filename: str, ext: str
) -> Sheet:
    """The incoming file as a hidden sheet in the first target's project."""
    targets = workflow.targets or []
    first = await _own_sheet(db, user, targets[0]["sheet_id"]) if targets else None
    if first is None:
        raise HTTPException(
            status_code=400,
            detail="This workflow's target sheet no longer exists. Pick a target first.",
        )

    sheet_id = uuid.uuid4()
    os.makedirs(_WORK_DIR, exist_ok=True)
    tmp_parquet = os.path.abspath(os.path.join(_WORK_DIR, f"{uuid.uuid4().hex}.parquet"))
    try:
        info = await asyncio.to_thread(_READERS[ext], os.path.abspath(src_path), tmp_parquet)
        url = await asyncio.to_thread(
            get_base_file_store().put, tmp_parquet, base_file_key(sheet_id)
        )
    finally:
        if os.path.exists(tmp_parquet):
            try:
                os.remove(tmp_parquet)
            except OSError:
                pass

    staging = Sheet(
        id=sheet_id,
        project_id=first.project_id,
        user_id=user.id,
        name=f"{filename} (incoming)",
        base_file_url=url,
        base_row_count=info["row_count"],
        base_col_schema=info["columns"],
        row_count=info["row_count"],
        col_count=len(info["columns"]),
        hidden=True,
    )
    db.add(staging)
    await db.flush()
    return staging


def _current_columns(
    base_url: str, deltas: list[dict], attachments: list[dict] | None = None
) -> list[str]:
    con = pl.open_staging_connection(base_url, deltas, attachments)
    try:
        return pl.table_columns(con, "base_raw")
    finally:
        con.close()


async def _stage_document(
    db: AsyncSession, user: User, workflow: Workflow, data: bytes, filename: str,
    *, text: str | None = None, email_note: str = "",
) -> tuple[Sheet, dict]:
    """A PDF or image, read INTO the first target's columns.

    The staged sheet therefore already has the target's column names, so the
    name-matching in `plan_landing` lines it up with no mapping at all.
    Returns the staging sheet and what the extraction measured.
    """
    targets = workflow.targets or []
    first = await _own_sheet(db, user, targets[0]["sheet_id"]) if targets else None
    if first is None or not first.base_file_url:
        raise HTTPException(
            status_code=400,
            detail="This workflow's target sheet no longer exists. Pick a target first.",
        )
    columns = await asyncio.to_thread(
        _current_columns, first.base_file_url, await get_deltas(db, first.id),
        await get_sheet_attachments(db, first.id),
    )

    from app.ai.llm_json import LLMError, call_json

    if text is None:
        text = await parse_file_bytes_to_markdown(data, filename)
    try:
        result = await extract_rows(
            text, columns, call_json,
            instructions=(workflow.source or {}).get("instructions") or "",
            email_note=email_note,
            filename=filename,
        )
    except (ExtractionError, LLMError) as e:
        raise HTTPException(status_code=422, detail=str(e))
    if not result["rows"]:
        raise HTTPException(
            status_code=422,
            detail="Nothing in this document matches the sheet's columns ("
                   + ", ".join(columns[:8]) + ("…" if len(columns) > 8 else "") + ").",
        )

    sheet_id = uuid.uuid4()
    base = await base_from_rows(sheet_id, result["headers"], result["rows"])
    staging = Sheet(
        id=sheet_id,
        project_id=first.project_id,
        user_id=user.id,
        name=f"{filename} (incoming)",
        base_file_url=base["base_file_url"],
        base_row_count=base["row_count"],
        base_col_schema=base["columns"],
        row_count=base["row_count"],
        col_count=len(base["columns"]),
        hidden=True,
    )
    db.add(staging)
    await db.flush()
    return staging, {
        "rows_extracted": result["extracted"],
        "unverified": result["unverified"],
        "rows_dropped": result["dropped"],
    }


def _log(run: WorkflowRun, action: str, **fields) -> None:
    """Note something that was done to this run, with the time it was done.

    The activity log is read from these notes. Before 2026-10-04 only the
    RESULT of a run was kept, so an older run can say what it added but not
    when a row was fixed or left out. Does not commit.
    """
    report = dict(run.report or {})
    report["log"] = list(report.get("log") or []) + [
        {"at": datetime.utcnow().isoformat(), "action": action, **fields}
    ]
    run.report = report


def _decisions(run: WorkflowRun) -> dict:
    """The user's per-row choices on held rows: {"add": [...], "exclude": [...]}."""
    d = (run.report or {}).get("decisions") or {}
    return {
        "add": sorted({int(i) for i in d.get("add") or []}),
        "exclude": sorted({int(i) for i in d.get("exclude") or []}),
    }


def _landed_sources(run: WorkflowRun) -> list[int]:
    """Staging rows already in a target. Read from the landing entries, so a
    landing undone (here or by Ctrl+Z in the sheet) frees its rows again."""
    return sorted({int(i) for e in (run.landed or []) for i in e.get("src") or []})


def _run_rules(workflow: Workflow, staging: Sheet) -> list[dict]:
    """The workflow's rules, plus the built-in one for a staged document."""
    names = {c.get("name") for c in (staging.base_col_schema or [])}
    extra = [_VERIFIED_RULE] if UNVERIFIED in names else []
    return extra + list(workflow.rules or [])


# ── Process: measure ─────────────────────────────────────────────────────────

def _transform(staging_url: str, deltas: list[dict], steps: list[dict]) -> dict:
    con = pl.open_staging_connection(staging_url, deltas)
    try:
        return wf.preflight(con, steps)
    finally:
        con.close()


def _measure(
    staging_url: str, staging_deltas: list[dict],
    target_url: str, target_deltas: list[dict],
    rules: list[dict], target: dict, *, fetch: bool,
    target_attachments: list[dict] | None = None,
    decisions: dict | None = None, already_added: list[int] | None = None,
    detail: bool = False,
) -> dict:
    """Check the rules and plan one target. With `fetch`, also return the rows;
    with `detail`, everything the run page shows."""
    decisions = decisions or {}
    con = pl.open_run_connection(
        staging_url, staging_deltas, target_url, target_deltas, target_attachments
    )
    try:
        rows_in = int(con.execute("SELECT COUNT(*) FROM staging").fetchone()[0])
        rule_results = pl.check_rules(con, rules)
        pl.release_rows(con, decisions.get("add") or [])
        plan = pl.plan_landing(
            con, target,
            left_out=decisions.get("exclude") or [],
            already_added=already_added or [],
        )
        out = {"rows_in": rows_in, "rules": rule_results,
               "held_total": plan["held"], "plan": plan}
        if fetch:
            out["columns"], out["rows"] = pl.landing_rows(con)
            out["sources"] = pl.kept_sources(con)
        if detail:
            out["detail"] = pl.run_detail(con, target, rules)
        return out
    finally:
        con.close()


async def _plan_targets(
    db: AsyncSession, user: User, workflow: Workflow, staging: Sheet, *, fetch: bool,
    run: WorkflowRun | None = None, detail: bool = False,
) -> list[dict]:
    """One measurement per target, each against that target's CURRENT state."""
    staging_deltas = await get_deltas(db, staging.id)
    decisions = _decisions(run) if run is not None else {}
    already = _landed_sources(run) if run is not None else []
    measured = []
    for target in workflow.targets or []:
        sheet = await _own_sheet(db, user, target.get("sheet_id"))
        if sheet is None or not sheet.base_file_url:
            raise pl.PipelineError(
                "A target sheet of this workflow no longer exists. "
                "Edit the workflow and pick the target again."
            )
        result = await asyncio.to_thread(
            _measure, staging.base_file_url, staging_deltas,
            sheet.base_file_url, await get_deltas(db, sheet.id),
            _run_rules(workflow, staging), target, fetch=fetch,
            target_attachments=await get_sheet_attachments(db, sheet.id),
            decisions=decisions, already_added=already, detail=detail,
        )
        measured.append({"sheet": sheet, **result})
    if not measured:
        raise pl.PipelineError("This workflow has no target sheet.")
    return measured


def _report_targets(measured: list[dict]) -> list[dict]:
    return [
        {"sheet_id": str(m["sheet"].id), "sheet_name": m["sheet"].name, **m["plan"]}
        for m in measured
    ]


async def _fail(db: AsyncSession, run: WorkflowRun, message: str) -> None:
    run.status = "failed"
    run.error = message
    run.finished_at = datetime.utcnow()
    await db.commit()


async def process_run(
    db: AsyncSession, user: User, workflow: Workflow, run: WorkflowRun, staging: Sheet
) -> None:
    """Replay the steps on staging, then measure what would land. Commits."""
    report = dict(run.report or {})
    # What the file called its columns. Shown beside a mapping error, which is
    # only useful if the user can see the names it should have used.
    report["incoming_columns"] = [c.get("name") for c in (staging.base_col_schema or [])]

    # Steps are applied to staging ONCE. A reprocess (after the user fixes the
    # mapping, say) must not run "add 10% to Amount" a second time.
    if (workflow.steps or []) and not report.get("transformed"):
        deltas = await get_deltas(db, staging.id)
        try:
            pre = await asyncio.to_thread(
                _transform, staging.base_file_url, deltas, workflow.steps
            )
        except wf.WorkflowError as e:
            return await _fail(db, run, str(e))
        report["steps"] = pre["steps"]
        if not pre["ok"]:
            failed = next((s for s in pre["steps"] if not s.get("ok")), {})
            run.report = report
            return await _fail(
                db, run,
                f"Step {failed.get('index', 0) + 1} ({failed.get('purpose') or 'change'}) "
                f"cannot run on this file: {failed.get('error', 'unknown error')}",
            )
        entries = wf.deltas_from_steps(workflow.steps, pre)
        if entries:
            await append_deltas(db, staging.id, entries)
        report["transformed"] = True
        run.report = report
        await db.commit()

    try:
        measured = await _plan_targets(db, user, workflow, staging, fetch=False, run=run)
    except pl.PipelineError as e:
        run.report = report
        return await _fail(db, run, str(e))

    report.update({
        "rows_in": measured[0]["rows_in"],
        "rules": measured[0]["rules"],
        "held": measured[0]["held_total"],
        "targets": _report_targets(measured),
    })
    run.report = report
    run.status = _status_after_measure(run, measured)
    run.error = None
    await db.commit()


def _status_after_measure(run: WorkflowRun, measured: list[dict]) -> str:
    """ready = rows are waiting to be added or decided on, none added yet.
    closed = nothing was added and nothing is waiting (every row was a
    duplicate, or left out) - it must not sit in "Waiting for you" forever.
    Once some rows are in, the run stays open ("needs_review") while anything
    is still held or waiting to be added."""
    pending = sum(m["plan"]["held"] + m["plan"]["landing"] for m in measured)
    if not run.landed:
        return "ready" if pending else "closed"
    return "needs_review" if pending else "landed"


# ── Land: commit ─────────────────────────────────────────────────────────────

def _write_landing(run_id, sheet_id, columns, rows) -> str:
    os.makedirs(_WORK_DIR, exist_ok=True)
    tmp = os.path.abspath(os.path.join(_WORK_DIR, f"{uuid.uuid4().hex}.parquet"))
    try:
        pl.write_landing_parquet(columns, rows, tmp)
        return get_base_file_store().put(tmp, pl.landing_file_key(run_id, sheet_id))
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


async def land_run(
    db: AsyncSession, user: User, workflow: Workflow, run: WorkflowRun, staging: Sheet
) -> None:
    """Write each target's rows and append one `insert_file` delta per target.

    Every delta goes in ONE database transaction. If any target fails, the
    transaction is rolled back and the Parquet files already written are
    removed — a run that reached two of its three sheets is not a state anyone
    should have to untangle.
    """
    try:
        measured = await _plan_targets(db, user, workflow, staging, fetch=True, run=run)
    except pl.PipelineError as e:
        return await _fail(db, run, str(e))

    written: list[str] = []
    landed: list[dict] = []
    # A run can land more than once: first the rows that passed, later the
    # held rows once they are fixed. Each landing is numbered so Undo takes
    # back the latest one, not all of them.
    landing_no = 1 + max((int(e.get("landing") or 1) for e in run.landed or []), default=0)
    try:
        for m in measured:
            if not m["rows"]:
                continue
            url = await asyncio.to_thread(
                _write_landing, run.id, m["sheet"].id, m["columns"], m["rows"]
            )
            written.append(url)
            batch_id = await append_deltas(
                db, m["sheet"].id,
                [pl.landing_delta(url, len(m["rows"]), run.source_filename or "a file")],
            )
            landed.append({
                "sheet_id": str(m["sheet"].id),
                "sheet_name": m["sheet"].name,
                "batch_id": str(batch_id),
                "url": url,
                "rows": len(m["rows"]),
                "landing": landing_no,
                "src": m["sources"],
                "at": datetime.utcnow().isoformat(),
            })

        report = dict(run.report or {})
        report.update({
            "rows_in": measured[0]["rows_in"],
            "rules": measured[0]["rules"],
            "held": measured[0]["held_total"],
            "targets": _report_targets(measured),
        })
        run.report = report
        if landed:
            _log(run, "added", rows=sum(e["rows"] for e in landed),
                 sheets=[e["sheet_name"] for e in landed],
                 held=measured[0]["held_total"],
                 duplicates=sum(m["plan"]["duplicates"] for m in measured))
        run.landed = list(run.landed or []) + landed
        # Rows held back by a rule are still waiting in staging.
        run.status = "needs_review" if measured[0]["held_total"] else "landed"
        run.error = None
        run.finished_at = datetime.utcnow()
        workflow.run_count = (workflow.run_count or 0) + 1
        await db.commit()
    except Exception:
        await db.rollback()
        for url in written:
            release_base_file(url)
        raise


# ── Endpoints: start and list runs ───────────────────────────────────────────

def file_ext(filename: str) -> str:
    return filename.lower().rsplit(".", 1)[-1] if "." in filename else ""


def accepts(filename: str) -> bool:
    ext = file_ext(filename)
    return ext in _READERS or ext in _DOCUMENTS


async def run_file(
    db: AsyncSession,
    user: User,
    workflow: Workflow,
    data: bytes,
    filename: str,
    *,
    text: str | None = None,
    email_note: str = "",
    inbound_message_id=None,
    hold: bool = False,
    max_bytes: int = 50 * 1024 * 1024,
) -> WorkflowRun:
    """Put one file through a pipeline workflow: stage, process, maybe land.

    `hold` stops before landing even on an auto-add workflow: the caller wants
    to look at the measured result first (an upload link accepts a file only
    if nothing in it is held).

    The single entry point for every way a file arrives — the drop zone and
    the email inbox both come through here, so they cannot drift apart.
    `text` is the document's already-parsed text when the caller has it (the
    inbox parses to decide whether a file is relevant, and must not pay the
    parser twice). Raises HTTPException with a user-facing message.
    """
    if workflow.kind != "pipeline":
        raise HTTPException(
            status_code=400,
            detail="This workflow replays steps on a sheet you choose; it has no "
                   "target to send a file to.",
        )
    ext = file_ext(filename)
    if not accepts(filename):
        raise HTTPException(
            status_code=400,
            detail="Send a .csv, .xlsx, .xls, .pdf or an image (.png, .jpg).",
        )
    if len(data) > max_bytes:
        raise HTTPException(
            status_code=400, detail=f"That file is over {max_bytes // (1024 * 1024)} MB."
        )

    document: dict | None = None
    if ext in _DOCUMENTS:
        try:
            staging, document = await _stage_document(
                db, user, workflow, data, filename, text=text, email_note=email_note,
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.exception("document staging failed")
            raise HTTPException(status_code=400, detail=f"Could not read that document: {e}")
    else:
        os.makedirs(_WORK_DIR, exist_ok=True)
        src = os.path.join(_WORK_DIR, f"{uuid.uuid4().hex}.{ext}")
        try:
            with open(src, "wb") as out:
                out.write(data)
            try:
                staging = await _stage_upload(db, user, workflow, src, filename, ext)
            except HTTPException:
                raise
            except Exception as e:
                logger.exception("staging failed")
                raise HTTPException(status_code=400, detail=f"Could not read that file: {e}")
        finally:
            if os.path.exists(src):
                try:
                    os.remove(src)
                except OSError:
                    pass

    run = WorkflowRun(
        id=uuid.uuid4(),
        workflow_id=workflow.id,
        user_id=user.id,
        status="staged",
        source_filename=filename,
        staging_sheet_id=staging.id,
        inbound_message_id=inbound_message_id,
        report={"document": document} if document else {},
        landed=[],
    )
    db.add(run)
    await db.commit()

    await process_run(db, user, workflow, run, staging)
    if run.status == "ready" and workflow.auto_land and not hold:
        await land_run(db, user, workflow, run, staging)
    run.staging_project_id = staging.project_id          # for the view only
    return run


@workflow_router.post("/{workflow_id}/runs")
async def start_run(
    workflow_id: UUID,
    file: UploadFile = FastAPIFile(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Put a file through a pipeline workflow.

    Returns the run with its measured report. Unless the workflow lands
    automatically, nothing has been written to a target yet.
    """
    workflow = await _workflow_or_404(workflow_id, current_user, db)
    run = await run_file(
        db, current_user, workflow, await file.read(), file.filename or "upload.csv"
    )
    return _run_view(run, staging_project_id=str(run.staging_project_id))


@workflow_router.get("/{workflow_id}/runs")
async def list_runs(
    workflow_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    workflow = await _workflow_or_404(workflow_id, current_user, db)
    runs = (
        await db.execute(
            select(WorkflowRun)
            .where(WorkflowRun.workflow_id == workflow.id)
            .order_by(WorkflowRun.created_at.desc())
        )
    ).scalars().all()
    # Where each run's staged file can be opened, in one query.
    staging_ids = [r.staging_sheet_id for r in runs if r.staging_sheet_id]
    project_of = {}
    if staging_ids:
        project_of = dict(
            (
                await db.execute(
                    select(Sheet.id, Sheet.project_id).where(Sheet.id.in_(staging_ids))
                )
            ).all()
        )
    return {"runs": [
        _run_view(
            r,
            staging_project_id=(
                str(project_of[r.staging_sheet_id])
                if r.staging_sheet_id in project_of else None
            ),
        )
        for r in runs
    ]}


# ── Endpoints: one run ───────────────────────────────────────────────────────

def _latest_landing(run: WorkflowRun) -> list[dict]:
    """The entries of this run's most recent landing - what Undo takes back."""
    entries = run.landed or []
    if not entries:
        return []
    last = max(int(e.get("landing") or 1) for e in entries)
    return [e for e in entries if int(e.get("landing") or 1) == last]


async def _undo_blockers(db: AsyncSession, run: WorkflowRun) -> list[str]:
    """Targets where this run's latest landing is no longer the newest change."""
    blocked = []
    for entry in _latest_landing(run):
        newest = await last_batch(db, uuid.UUID(entry["sheet_id"]))
        if newest is None or newest["batch_id"] != entry["batch_id"]:
            blocked.append(entry.get("sheet_name") or entry["sheet_id"])
    return blocked


@router.get("/{run_id}")
async def get_run(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _run_or_404(run_id, current_user, db)
    staging = await _own_sheet(db, current_user, run.staging_sheet_id)
    can_undo = (
        run.status in _LANDED and bool(run.landed) and not await _undo_blockers(db, run)
    )
    return _run_view(
        run,
        staging_project_id=str(staging.project_id) if staging else None,
        can_undo=can_undo,
    )


@router.get("/{run_id}/detail")
async def get_run_detail(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Everything the run page shows: where the file came from, what each rule
    found, the rows that will be added, and every held row with the rule it
    broke and the cells that rule read. Measured now, against the target's
    current state - the same measurement Add uses."""
    run = await _run_or_404(run_id, current_user, db)
    workflow = await _workflow_or_404(run.workflow_id, current_user, db)
    staging = await _own_sheet(db, current_user, run.staging_sheet_id)
    can_undo = (
        run.status in _LANDED and bool(run.landed) and not await _undo_blockers(db, run)
    )
    out: dict = {
        "run": _run_view(
            run,
            staging_project_id=str(staging.project_id) if staging else None,
            can_undo=can_undo,
        ),
        "workflow": {"id": str(workflow.id), "name": workflow.name,
                     "auto_land": bool(workflow.auto_land)},
        "decisions": _decisions(run),
        "source": None,
        "rules": [],
    }

    if run.inbound_message_id:
        msg = (
            await db.execute(
                select(InboundMessage).where(InboundMessage.id == run.inbound_message_id)
            )
        ).scalars().first()
        siblings = (
            await db.execute(
                select(WorkflowRun)
                .where(WorkflowRun.inbound_message_id == run.inbound_message_id)
                .order_by(WorkflowRun.created_at)
            )
        ).scalars().all()
        if msg is not None:
            out["source"] = {
                "kind": "email",
                "from": msg.from_addr,
                "subject": msg.subject,
                "received_at": msg.received_at.isoformat() if msg.received_at else None,
                "files": [
                    {
                        "run_id": str(r.id),
                        "filename": r.source_filename,
                        "status": r.status,
                        "held": int((r.report or {}).get("held") or 0),
                        "rows_in": int((r.report or {}).get("rows_in") or 0),
                    }
                    for r in siblings
                ],
            }
    link = (run.report or {}).get("link")
    if out["source"] is None and link:
        out["source"] = {"kind": "link", "label": link.get("label"), "note": link.get("note") or "",
                         "received_at": run.created_at.isoformat() if run.created_at else None}
    if out["source"] is None:
        out["source"] = {"kind": "upload",
                         "received_at": run.created_at.isoformat() if run.created_at else None}

    if staging is None or not staging.base_file_url:
        out["problem"] = "The incoming file for this run is no longer stored."
        return out
    rules = _run_rules(workflow, staging)
    out["rules"] = [
        {"id": str(r.get("id") or r.get("name")), "name": r.get("name"),
         "text": r.get("text") or r.get("name"),
         "severity": "warn" if r.get("severity") == "warn" else "block"}
        for r in rules
    ]
    try:
        measured = await _plan_targets(
            db, current_user, workflow, staging, fetch=False, run=run, detail=True
        )
    except pl.PipelineError as e:
        out["problem"] = str(e)
        return out
    m = measured[0]
    out.update({
        "rows_in": m["rows_in"],
        "rule_results": m["rules"],
        "plan": m["plan"],
        "detail": m["detail"],
        "target": {"sheet_id": str(m["sheet"].id), "sheet_name": m["sheet"].name,
                   "project_id": str(m["sheet"].project_id)},
    })
    return out


class RowAction(BaseModel):
    # add_anyway / leave_out / hold (undo either choice) take `rowids`;
    # fix takes one rowid, a TARGET column and the new value.
    action: Literal["add_anyway", "leave_out", "hold", "fix"]
    rowids: list[int] = []
    column: Optional[str] = None
    value: Optional[str] = None


@router.post("/{run_id}/rows")
async def act_on_rows(
    run_id: UUID,
    body: RowAction,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The user's decision on held rows. Nothing is added to a sheet here:
    the run is measured again and the counts change; Add still does the adding."""
    run = await _run_or_404(run_id, current_user, db)
    if run.status not in ("ready", "undone", "needs_review", "closed"):
        raise HTTPException(status_code=400, detail="This run has nothing waiting to decide on.")
    ids = sorted({int(i) for i in body.rowids})
    if not ids:
        raise HTTPException(status_code=400, detail="Which row?")
    if set(ids) & set(_landed_sources(run)):
        raise HTTPException(
            status_code=400,
            detail="That row is already in the sheet. Undo the addition first to change it.",
        )
    workflow = await _workflow_or_404(run.workflow_id, current_user, db)
    staging = await _staging_or_fail(db, current_user, run)

    if body.action == "fix":
        if len(ids) != 1 or not body.column:
            raise HTTPException(status_code=400, detail="A fix needs one row and one column.")
        try:
            measured = await _plan_targets(
                db, current_user, workflow, staging, fetch=False, run=run, detail=True
            )
        except pl.PipelineError as e:
            raise HTTPException(status_code=400, detail=str(e))
        detail = measured[0]["detail"]
        if body.column not in detail["columns"]:
            raise HTTPException(
                status_code=400, detail=f'{measured[0]["sheet"].name} has no column "{body.column}".'
            )
        source_col = detail["editable"].get(body.column)
        if source_col is None:
            raise HTTPException(
                status_code=400,
                detail=f'"{body.column}" is worked out from other columns, so it '
                       "cannot be edited here. Fix the incoming file instead.",
            )
        await append_deltas(db, staging.id, [{
            "op": "sql",
            "payload": {"sql": pl.fix_value_sql(source_col, ids[0], body.value)},
            "summary": f"Fixed {body.column} on an incoming row",
        }])
        _log(run, "fixed", rows=1, column=body.column, value=body.value)
        await db.commit()
    else:
        d = _decisions(run)
        add, exclude = set(d["add"]), set(d["exclude"])
        if body.action == "add_anyway":
            add |= set(ids)
            exclude -= set(ids)
        elif body.action == "leave_out":
            exclude |= set(ids)
            add -= set(ids)
        else:  # hold: back to undecided
            add -= set(ids)
            exclude -= set(ids)
        report = dict(run.report or {})
        report["decisions"] = {"add": sorted(add), "exclude": sorted(exclude)}
        run.report = report
        _log(run, {"add_anyway": "added_anyway", "leave_out": "left_out",
                   "hold": "put_back"}[body.action], rows=len(ids))
        await db.commit()

    await process_run(db, current_user, workflow, run, staging)
    return _run_view(run, staging_project_id=str(staging.project_id))


def _discard_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


@router.get("/{run_id}/download")
async def download_landed(
    run_id: UUID,
    sheet_id: UUID,
    background: BackgroundTasks,
    format: str = "xlsx",
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Just the rows THIS run added to a target, in the target's columns.

    This is the file an ERP import wants: one delivery, in the template's
    layout — not the whole accumulated sheet. It is read straight from the
    Parquet the landing wrote, so it is exactly what landed.
    """
    run = await _run_or_404(run_id, current_user, db)
    # The latest landing in that sheet - "this batch" is the one just added.
    entry = next(
        (e for e in reversed(run.landed or []) if e.get("sheet_id") == str(sheet_id)), None
    )
    if entry is None:
        raise HTTPException(
            status_code=404, detail="This run has no rows landed in that sheet."
        )
    try:
        path = await asyncio.to_thread(export_sheet, entry["url"], [], format)
    except ExportError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(status_code=410, detail="That batch is no longer stored.")
    spec = FORMATS[format.lower()]
    background.add_task(_discard_file, path)
    stem = (run.source_filename or "batch").rsplit(".", 1)[0]
    return FileResponse(
        path,
        media_type=spec["media"],
        filename=safe_filename(f"{entry.get('sheet_name') or 'sheet'} - {stem}", spec["ext"]),
    )


@router.post("/{run_id}/reprocess")
async def reprocess_run(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Measure again — after the workflow's mapping or rules were edited, or
    after held rows were fixed in the staging sheet."""
    run = await _run_or_404(run_id, current_user, db)
    if run.status == "landed":
        raise HTTPException(status_code=400, detail="Everything in this run has been added.")
    workflow = await _workflow_or_404(run.workflow_id, current_user, db)
    staging = await _staging_or_fail(db, current_user, run)
    await process_run(db, current_user, workflow, run, staging)
    return _run_view(run, staging_project_id=str(staging.project_id))


@router.post("/{run_id}/land")
async def land(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _run_or_404(run_id, current_user, db)
    if run.status not in ("ready", "undone", "needs_review"):
        raise HTTPException(
            status_code=400,
            detail={
                "landed": "Everything in this run has been added.",
                "closed": "This file has no rows to add.",
                "failed": "This run failed and has nothing to land. Fix the "
                          "workflow, then reprocess it.",
            }.get(run.status, f"This run is not ready to land (status: {run.status})."),
        )
    workflow = await _workflow_or_404(run.workflow_id, current_user, db)
    staging = await _staging_or_fail(db, current_user, run)
    await land_run(db, current_user, workflow, run, staging)
    return _run_view(run, staging_project_id=str(staging.project_id))


@router.post("/{run_id}/undo")
async def undo_run(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Take a landed run back out of every target.

    Only while it is still the newest change on each of them. Dropping a delta
    from the middle of a log can break the statements after it, so that is
    refused outright rather than attempted.
    """
    run = await _run_or_404(run_id, current_user, db)
    if run.status not in _LANDED or not run.landed:
        raise HTTPException(status_code=400, detail="This run has nothing landed to undo.")

    blocked = await _undo_blockers(db, run)
    if blocked:
        raise HTTPException(
            status_code=409,
            detail="This run can no longer be undone as a whole: "
                   + ", ".join(blocked)
                   + " has been changed since it landed. Undo those later "
                     "changes first, or remove the rows by hand.",
        )

    urls = []
    latest = _latest_landing(run)
    for entry in latest:
        reverted = await revert_last_batch(db, uuid.UUID(entry["sheet_id"]))
        urls.extend((reverted or {}).get("files", []))
    taken = {e["batch_id"] for e in latest}
    _log(run, "undone", rows=sum(int(e.get("rows") or 0) for e in latest),
         sheets=[e.get("sheet_name") for e in latest])
    run.landed = [e for e in run.landed if e["batch_id"] not in taken]
    if run.landed:
        # Earlier landings stay; the rows of this one are waiting again.
        workflow = await _workflow_or_404(run.workflow_id, current_user, db)
        staging = await _staging_or_fail(db, current_user, run)
        await process_run(db, current_user, workflow, run, staging)
    else:
        run.status = "undone"
    run.finished_at = datetime.utcnow()
    await db.commit()
    # After the commit: a file removed before it would leave deltas pointing at
    # nothing if the commit then failed.
    for url in urls:
        release_base_file(url)
    return _run_view(run)


@router.delete("/{run_id}")
async def discard_run(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Throw away a run and its staged file. Landed rows are NOT removed — a
    landed run has to be undone first, so nothing disappears by accident."""
    run = await _run_or_404(run_id, current_user, db)
    if run.status in _LANDED and run.landed:
        raise HTTPException(
            status_code=400,
            detail="This run's rows are in a sheet. Undo the run before discarding it.",
        )
    staging = await _own_sheet(db, current_user, run.staging_sheet_id)
    if staging is not None:
        await purge_sheets(db, [staging])       # deletes the run row with it
    else:
        await db.delete(run)
    await db.commit()
    return {"deleted": True}


# ── Called from the sheet's own undo ─────────────────────────────────────────

async def note_batch_reverted(db: AsyncSession, user_id, batch_id: str) -> None:
    """A landing was undone from the SHEET (Ctrl+Z), not from the run page.

    The run must stop claiming those rows are in the sheet. Does not commit.
    """
    runs = (
        await db.execute(
            select(WorkflowRun).where(
                WorkflowRun.user_id == user_id, WorkflowRun.status.in_(_LANDED)
            )
        )
    ).scalars().all()
    for run in runs:
        remaining = [e for e in (run.landed or []) if e.get("batch_id") != batch_id]
        if len(remaining) != len(run.landed or []):
            run.landed = remaining
            if not remaining:
                run.status = "undone"
