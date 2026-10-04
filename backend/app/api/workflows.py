"""
Workflow endpoints: save a cleaning session, replay it on the next file.

The run is deliberately a TWO-STEP flow, like every other write in this
product: preflight reports what each step will do against *this* sheet, the
user approves, and only then is anything committed. A workflow built last month
against a file whose columns have since been renamed must fail visibly at the
preview, not halfway through the data.
"""
import asyncio
import logging
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete as sa_delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import pipeline as pl
from app.ai import workflows as wf
from app.ai.projection import UnsafeSQLError, get_base_projection, is_write_sql, validate_sql
from app.api.auth import get_current_user
from app.db.cleanup import purge_sheets
from app.db.delta_log import append_deltas, get_deltas
from app.db.models import Sheet, User, Workflow, WorkflowRun
from app.db.session import get_db
from app.files.attachments import get_sheet_attachments

logger = logging.getLogger(__name__)
router = APIRouter()


# A run the user still has something to do on: nothing added yet, or some
# rows added and others still held or waiting.
_WAITING = ("ready", "needs_review")


def _view(w: Workflow) -> dict:
    return {
        "id": str(w.id),
        "name": w.name,
        "description": w.description,
        "steps": w.steps or [],
        "step_count": len(w.steps or []),
        "columns_required": wf.describe(w.steps or [])["columns_required"],
        "source_sheet_name": w.source_sheet_name,
        "run_count": w.run_count or 0,
        "created_at": w.created_at.isoformat() if w.created_at else None,
        # 'replay' = steps run on a sheet the user picks. 'pipeline' = a file
        # arrives and lands in `targets` after `rules` have been checked.
        "kind": w.kind or "replay",
        "rules": w.rules or [],
        "targets": w.targets or [],
        "auto_land": bool(w.auto_land),
        "instructions": (w.source or {}).get("instructions") or "",
        # What the email router believes this workflow takes (written by the
        # model, see inbox/router.py). None until its first routed email.
        "card": ((w.source or {}).get("card") or {}).get("text"),
        # Email intake. The address exists only when a mailbox is configured.
        "email_enabled": bool((w.source or {}).get("email_enabled")),
        "allowed_senders": (w.source or {}).get("allowed_senders") or [],
        "email_address": _email_address(w),
        "mailbox": _mailbox(),
    }


def _mailbox() -> str | None:
    from app.inbox.imap import config_from_env

    cfg = config_from_env()
    return cfg.mailbox if cfg else None


def _email_address(w: Workflow) -> str | None:
    from app.inbox.imap import config_from_env
    from app.inbox.mail import workflow_address

    cfg = config_from_env()
    tag = (w.source or {}).get("email_tag")
    if cfg is None or not tag:
        return None
    return workflow_address(cfg.mailbox, tag)


async def _sheet_or_404(sheet_id: UUID, user: User, db: AsyncSession) -> Sheet:
    sheet = (
        await db.execute(
            select(Sheet).where(Sheet.id == sheet_id, Sheet.user_id == user.id)
        )
    ).scalars().first()
    if not sheet:
        raise HTTPException(status_code=404, detail="Sheet not found")
    if not sheet.base_file_url:
        raise HTTPException(status_code=410, detail="Base file is no longer available")
    return sheet


async def _workflow_or_404(wid: UUID, user: User, db: AsyncSession) -> Workflow:
    w = (
        await db.execute(
            select(Workflow).where(Workflow.id == wid, Workflow.user_id == user.id)
        )
    ).scalars().first()
    if not w:
        raise HTTPException(status_code=404, detail="Workflow not found")
    return w


class SaveRequest(BaseModel):
    sheet_id: UUID
    name: str
    description: str | None = None


@router.post("")
async def save_workflow(
    body: SaveRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Turn everything done to a sheet into a reusable workflow."""
    sheet = await _sheet_or_404(body.sheet_id, current_user, db)
    deltas = await get_deltas(db, sheet.id)
    steps = wf.steps_from_deltas(deltas)
    if not steps:
        # Manual cell edits are addressed by __rowid and cannot be replayed on a
        # different file, so a sheet edited only by hand has nothing to save.
        raise HTTPException(
            status_code=400,
            detail="Nothing to save yet - make some changes to this sheet first. "
                   "(Manual cell edits can't be replayed on another file.)",
        )

    row = Workflow(
        user_id=current_user.id,
        name=body.name.strip() or "Untitled workflow",
        description=(body.description or "").strip() or None,
        steps=steps,
        source_sheet_id=sheet.id,
        source_sheet_name=sheet.name,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _view(row)


@router.get("")
async def list_workflows(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.execute(
            select(Workflow)
            # Reconciliations are stored as workflows of their own kind and
            # have their own list (api/reconciliations.py).
            .where(Workflow.user_id == current_user.id, Workflow.kind != "reconcile")
            .order_by(Workflow.created_at.desc())
        )
    ).scalars().all()
    return {"workflows": [_view(w) for w in rows]}


@router.get("/summary")
async def workflows_summary(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Counts for the frame and the overview, measured from runs — never
    estimated. "This week" is the last 7 days."""
    from datetime import datetime, timedelta

    flows = (
        await db.execute(select(Workflow).where(
            Workflow.user_id == current_user.id, Workflow.kind != "reconcile"))
    ).scalars().all()
    runs = (
        await db.execute(select(WorkflowRun).where(WorkflowRun.user_id == current_user.id))
    ).scalars().all()
    since = datetime.utcnow() - timedelta(days=7)
    recent = [r for r in runs if r.created_at and r.created_at >= since]

    def landed_rows(r):
        return sum(int(e.get("rows") or 0) for e in (r.landed or []))

    def report_sum(r, key):
        return sum(int(t.get(key) or 0) for t in ((r.report or {}).get("targets") or []))

    by_flow: dict = {}
    for r in sorted(runs, key=lambda r: r.created_at or since):
        by_flow.setdefault(str(r.workflow_id), []).append(r)

    def brief(r):
        return {
            "id": str(r.id),
            "workflow_id": str(r.workflow_id),
            "status": r.status,
            "source_filename": r.source_filename,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "landing": report_sum(r, "landing"),
            "held": int((r.report or {}).get("held") or 0),
            "duplicates": report_sum(r, "duplicates"),
            "added": landed_rows(r),
            "error": r.error,
            "from_email": bool(r.inbound_message_id),
        }

    names = {str(w.id): w.name for w in flows}

    # Held rows by rule, this week. A row that breaks two rules counts under
    # both: the question this answers is "which rule is catching things".
    by_rule: dict[str, int] = {}
    for r in recent:
        for rule in (r.report or {}).get("rules") or []:
            if rule.get("failing") and rule.get("severity") != "warn":
                by_rule[rule["name"]] = by_rule.get(rule["name"], 0) + int(rule["failing"])

    def outcome(r) -> str:
        if r.status == "failed":
            return "failed"
        if r.status == "closed":
            return "nothing"
        if int((r.report or {}).get("held") or 0):
            return "held"
        if r.status in ("landed", "needs_review"):
            return "added"
        return "waiting"

    outcomes: dict[str, int] = {}
    for r in recent:
        outcomes[outcome(r)] = outcomes.get(outcome(r), 0) + 1

    waiting_runs = [
        {**brief(r), "workflow_name": names.get(str(r.workflow_id), "")}
        for r in sorted(runs, key=lambda r: r.created_at or since, reverse=True)
        if r.status in _WAITING
    ]

    return {
        "per_workflow": {
            wid: {"runs": len(rs), "last_run": brief(rs[-1])} for wid, rs in by_flow.items()
        },
        "waiting_runs": waiting_runs[:20],
        "workflows": len(flows),
        "active": sum(1 for w in flows if w.kind == "pipeline"),
        "waiting": sum(1 for r in runs if r.status in _WAITING),
        "held_by_rule": [
            {"rule": k, "rows": v}
            for k, v in sorted(by_rule.items(), key=lambda kv: -kv[1])[:8]
        ],
        # What became of each file this week. Every file is in exactly one.
        "outcomes": outcomes,
        "recent_runs": [
            {**brief(r), "workflow_name": names.get(str(r.workflow_id), ""),
             "rows_in": int((r.report or {}).get("rows_in") or 0)}
            for r in sorted(runs, key=lambda r: r.created_at or since, reverse=True)[:8]
        ],
        "week": {
            "files": len(recent),
            "rows_added": sum(landed_rows(r) for r in recent),
            "rows_held": sum(int((r.report or {}).get("held") or 0) for r in recent),
            "duplicates": sum(report_sum(r, "duplicates") for r in recent),
            "failed": sum(1 for r in recent if r.status == "failed"),
        },
    }


@router.delete("/{workflow_id}")
async def delete_workflow(
    workflow_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a workflow and its run history.

    Rows it already landed STAY in their sheets — they are the user's data now,
    not the workflow's. What goes is the staged copy of each incoming file.
    """
    w = await _workflow_or_404(workflow_id, current_user, db)
    staging_ids = [
        sid for sid in (
            await db.execute(
                select(WorkflowRun.staging_sheet_id).where(WorkflowRun.workflow_id == w.id)
            )
        ).scalars().all() if sid
    ]
    if staging_ids:
        staging = (
            await db.execute(
                select(Sheet).where(Sheet.id.in_(staging_ids), Sheet.hidden.is_(True))
            )
        ).scalars().all()
        await purge_sheets(db, list(staging))
    await db.execute(sa_delete(WorkflowRun).where(WorkflowRun.workflow_id == w.id))
    # Its received mail, and the attachment files stored with each message.
    from app.db.cleanup import release_base_file
    from app.db.models import InboundMessage
    mail = (
        await db.execute(select(InboundMessage).where(InboundMessage.workflow_id == w.id))
    ).scalars().all()
    files = [a.get("url") for m in mail for a in (m.attachments or []) if a.get("url")]
    await db.execute(sa_delete(InboundMessage).where(InboundMessage.workflow_id == w.id))
    await db.delete(w)
    await db.commit()
    for url in files:
        release_base_file(url)
    return {"deleted": True}


# ── Pipelines: a workflow with a target ──────────────────────────────────────

class PipelineBody(BaseModel):
    name: str | None = None
    description: str | None = None
    # Cleaning steps, run on the incoming file before anything is checked.
    # Either given directly, or lifted from a sheet the user cleaned by hand.
    steps: list[dict] | None = None
    steps_from_sheet_id: UUID | None = None
    rules: list[dict] | None = None
    targets: list[dict] | None = None
    auto_land: bool | None = None
    # Free text about the documents this workflow receives ("Amount is the
    # grand total including GST"). Only used when a PDF or image is read.
    instructions: str | None = None
    # Email intake: on/off, and who may send to the workflow's address
    # (exact addresses, or "@company.com" for anyone there).
    email_enabled: bool | None = None
    allowed_senders: list[str] | None = None


def _clean_steps(steps: list[dict]) -> list[dict]:
    """Same guard a replayed step gets, applied when the workflow is SAVED —
    a step that could never run should be refused now, not on the first file."""
    out = []
    for i, step in enumerate(steps or []):
        sql = str((step or {}).get("sql") or "").strip()
        if not sql:
            continue
        try:
            if not is_write_sql(sql):
                raise UnsafeSQLError("a step must change data (UPDATE / DELETE / INSERT / ALTER)")
            validate_sql(sql, allow_write=True)
        except UnsafeSQLError as e:
            raise HTTPException(status_code=400, detail=f"Step {i + 1} is not usable: {e}")
        out.append({
            "sql": sql,
            "purpose": str(step.get("purpose") or "change"),
            "columns": sorted(wf.columns_referenced(sql)),
        })
    return out


async def _apply_pipeline_body(
    w: Workflow, body: PipelineBody, user: User, db: AsyncSession
) -> None:
    if body.name is not None:
        w.name = body.name.strip() or "Untitled workflow"
    if body.description is not None:
        w.description = body.description.strip() or None
    if body.steps_from_sheet_id is not None:
        source = await _sheet_or_404(body.steps_from_sheet_id, user, db)
        w.steps = wf.steps_from_deltas(await get_deltas(db, source.id))
        w.source_sheet_id, w.source_sheet_name = source.id, source.name
    elif body.steps is not None:
        w.steps = _clean_steps(body.steps)
    if body.rules is not None:
        w.rules = pl.clean_rules(body.rules)
    if body.targets is not None:
        targets = pl.clean_targets(body.targets)
        for t in targets:
            # 404s on a sheet that is missing, not the user's, or has no data.
            await _sheet_or_404(UUID(t["sheet_id"]), user, db)
        w.targets = targets
    if body.auto_land is not None:
        w.auto_land = body.auto_land
    if body.instructions is not None:
        w.source = {**(w.source or {}), "instructions": body.instructions.strip()}
    if body.allowed_senders is not None:
        cleaned = []
        for s in body.allowed_senders:
            s = s.strip().lower()
            if s and ("@" in s) and s not in cleaned:
                cleaned.append(s)
        w.source = {**(w.source or {}), "allowed_senders": cleaned}
    if body.email_enabled is not None:
        src = dict(w.source or {})
        if body.email_enabled and not src.get("email_enabled"):
            # Mail is read from this moment on, never from before: switching a
            # workflow on must not sweep up a supplier's old emails.
            from datetime import datetime
            src["email_enabled_at"] = datetime.utcnow().isoformat()
        src["email_enabled"] = body.email_enabled
        if body.email_enabled and not src.get("email_tag"):
            # Short, unguessable enough to keep strangers from stumbling on it,
            # and valid in the local part of an address.
            src["email_tag"] = "wf-" + uuid4().hex[:6]
        w.source = src


@router.post("/pipeline")
async def create_pipeline(
    body: PipelineBody,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """A workflow that takes a file in and lands it in a target sheet."""
    w = Workflow(
        user_id=current_user.id,
        name="Untitled workflow",
        kind="pipeline",
        steps=[], rules=[], targets=[],
        auto_land=False,
        source={},
    )
    await _apply_pipeline_body(w, body, current_user, db)
    if not w.targets:
        raise HTTPException(
            status_code=400, detail="Pick the sheet this workflow should fill."
        )
    db.add(w)
    await db.commit()
    await db.refresh(w)
    return _view(w)


class RuleFromText(BaseModel):
    text: str
    # The incoming file's column names, which is what a rule is written over.
    columns: list[str]
    # A sheet whose rows look like what will arrive (the last staged file, or
    # the target). Its values show the model how dates and numbers are written,
    # and the rule is tried on its rows before it is returned.
    sample_sheet_id: UUID | None = None


@router.post("/rule-from-text")
async def rule_from_text(
    body: RuleFromText,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Turn "amount must be above zero" into the condition a run checks.

    The model writes it ONCE, here; every run afterwards executes the stored
    SQL with no model involved. It is executed against an empty table with
    these columns before it is returned, so a rule that names a column that
    does not exist is caught now rather than on the first file.
    """
    text_in = body.text.strip()
    columns = [c for c in body.columns if c]
    if not text_in:
        raise HTTPException(status_code=400, detail="Describe the rule first.")
    if not columns:
        raise HTTPException(
            status_code=400,
            detail="Pick the sheet to fill first, so the rule knows the column names.",
        )

    from app.ai.llm_json import LLMError, call_json

    samples: dict[str, list[str]] = {}
    sample_sheet = None
    if body.sample_sheet_id is not None:
        sample_sheet = (
            await db.execute(select(Sheet).where(
                Sheet.id == body.sample_sheet_id, Sheet.user_id == current_user.id))
        ).scalars().first()
    sample_deltas = await get_deltas(db, sample_sheet.id) if sample_sheet else []
    sample_attachments = (
        await get_sheet_attachments(db, sample_sheet.id) if sample_sheet else []
    )

    def _samples():
        con = pl.open_sample_connection(
            sample_sheet.base_file_url, sample_deltas, attachments=sample_attachments
        )
        try:
            return pl.sample_values(con)
        finally:
            con.close()

    if sample_sheet is not None and sample_sheet.base_file_url:
        samples = await asyncio.to_thread(_samples)

    prompt = "COLUMNS: " + ", ".join(f'"{c}"' for c in columns)
    shown = {c: v for c, v in samples.items() if c in columns}
    if shown:
        prompt += "\n\nSAMPLE VALUES:\n" + "\n".join(
            f'"{c}": ' + ", ".join(v) for c, v in shown.items())
    messages = [
        {"role": "system", "content": pl.RULE_PROMPT},
        {"role": "user", "content": prompt + "\n\nRULE: " + text_in},
    ]
    error = None
    for _ in range(2):
        try:
            parsed = await call_json(messages)
        except LLMError as e:
            raise HTTPException(status_code=502, detail=f"Could not write that rule: {e}")
        predicate = str(parsed.get("predicate_sql") or "").strip()
        if not predicate:
            # The model is allowed to say a rule cannot be expressed.
            raise HTTPException(
                status_code=422,
                detail=str(parsed.get("problem") or "That could not be turned into a rule."),
            )
        error = await asyncio.to_thread(pl.try_predicate, predicate, columns)
        if error is None:
            checked = None
            if sample_sheet is not None and sample_sheet.base_file_url and shown:
                def _check():
                    con = pl.open_sample_connection(
                        sample_sheet.base_file_url, sample_deltas,
                        attachments=sample_attachments,
                    )
                    try:
                        return pl.count_failing(con, predicate)
                    finally:
                        con.close()
                try:
                    failing, total = await asyncio.to_thread(_check)
                    checked = {"sheet": sample_sheet.name, "failing": failing, "rows": total}
                except Exception:                      # noqa: BLE001
                    checked = None
            return {
                "name": str(parsed.get("name") or text_in)[:80],
                "text": text_in,
                "predicate_sql": predicate,
                "severity": "block",
                # How the rule does on real rows. A rule that fails most of a
                # sheet of known-good rows probably does not mean what was said.
                "sample_check": checked,
            }
        messages = messages + [
            {"role": "assistant", "content": predicate},
            {"role": "user", "content":
                f"That condition failed to run: {error}. Return a corrected JSON object."},
        ]
    raise HTTPException(
        status_code=422, detail=f"That rule could not be made to run: {error}"
    )


@router.patch("/{workflow_id}")
async def update_workflow(
    workflow_id: UUID,
    body: PipelineBody,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    w = await _workflow_or_404(workflow_id, current_user, db)
    await _apply_pipeline_body(w, body, current_user, db)
    if w.kind == "pipeline" and not w.targets:
        raise HTTPException(
            status_code=400, detail="Pick the sheet this workflow should fill."
        )
    await db.commit()
    await db.refresh(w)
    return _view(w)


async def _preflight(w: Workflow, sheet: Sheet, db: AsyncSession) -> dict:
    headers = [c.get("name") for c in (sheet.base_col_schema or [])]
    deltas = await get_deltas(db, sheet.id)
    attachments = await get_sheet_attachments(db, sheet.id)

    def run():
        con, _cols, _meta = get_base_projection(
            sheet.base_file_url, headers, sheet.name, deltas, attachments
        )
        return wf.preflight(con, w.steps or [])

    return await asyncio.to_thread(run)


@router.post("/{workflow_id}/preflight")
async def preflight_workflow(
    workflow_id: UUID,
    sheet_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """What this workflow would do to this sheet. Nothing is committed.

    Every step is executed inside a transaction and rolled back, so the counts
    are exact and a missing column surfaces as the real database error rather
    than as a guess from parsing the SQL.
    """
    w = await _workflow_or_404(workflow_id, current_user, db)
    sheet = await _sheet_or_404(sheet_id, current_user, db)
    try:
        report = await _preflight(w, sheet, db)
    except wf.WorkflowError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"workflow": _view(w), "sheet_name": sheet.name, **report}


@router.post("/{workflow_id}/run")
async def run_workflow(
    workflow_id: UUID,
    sheet_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Apply the workflow as ONE undoable batch.

    Preflight runs again here rather than trusting a report the client sends
    back: the sheet may have changed since, and a count the server did not
    measure itself is not a count it should act on.
    """
    w = await _workflow_or_404(workflow_id, current_user, db)
    sheet = await _sheet_or_404(sheet_id, current_user, db)

    try:
        report = await _preflight(w, sheet, db)
    except wf.WorkflowError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not report["ok"]:
        failed = next((s for s in report["steps"] if not s.get("ok")), {})
        raise HTTPException(
            status_code=400,
            detail=f"Step {failed.get('index', 0) + 1} "
                   f"({failed.get('purpose') or 'change'}) cannot run on this "
                   f"sheet: {failed.get('error', 'unknown error')}",
        )

    entries = wf.deltas_from_steps(w.steps or [], report)
    if not entries:
        raise HTTPException(status_code=400, detail="This workflow changes nothing here")

    batch_id = await append_deltas(db, sheet.id, entries)
    w.run_count = (w.run_count or 0) + 1
    await db.commit()
    return {
        "applied": True,
        "batch_id": str(batch_id),
        "steps": report["steps"],
        "total_rows": report["total_rows"],
    }
