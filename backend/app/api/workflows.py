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
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import workflows as wf
from app.ai.projection import get_base_projection
from app.api.auth import get_current_user
from app.db.delta_log import append_deltas, get_deltas
from app.db.models import Sheet, User, Workflow
from app.db.session import get_db
from app.files.attachments import get_sheet_attachments

logger = logging.getLogger(__name__)
router = APIRouter()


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
    }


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
            .where(Workflow.user_id == current_user.id)
            .order_by(Workflow.created_at.desc())
        )
    ).scalars().all()
    return {"workflows": [_view(w) for w in rows]}


@router.delete("/{workflow_id}")
async def delete_workflow(
    workflow_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    w = await _workflow_or_404(workflow_id, current_user, db)
    await db.delete(w)
    await db.commit()
    return {"deleted": True}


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
