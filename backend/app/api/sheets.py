import asyncio
import logging
import os
import json
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import StreamingResponse, FileResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from uuid import UUID

from app.db.session import get_db
from app.db.models import Sheet, User, Project
from app.db.delta_log import get_deltas, append_deltas, revert_last_batch
from app.files.base_reader import read_window
from app.files.export import export_sheet, safe_filename, FORMATS, ExportError
from app.ai.projection import get_base_projection
from app.ai.sheet_writes import compute_write, WriteError
from app.ai import agent as sheet_agent
from app.api.auth import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter()

@router.get("/{sheet_id}")
async def get_sheet(
    sheet_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Sheet).where(Sheet.id == sheet_id, Sheet.user_id == current_user.id)
    )
    sheet = result.scalars().first()
    
    if not sheet:
        raise HTTPException(status_code=404, detail="Sheet not found")
        
    return {
        "id": str(sheet.id),
        "name": sheet.name,
        "project_id": str(sheet.project_id),
        # The client mounts the windowed renderer from these and pulls rows
        # from GET /{id}/rows. There is no other storage mode.
        "base_row_count": sheet.base_row_count,
        # Presentation rules, re-applied by the renderer on every painted band.
        "format_rules": sheet.format_rules or [],
        "base_columns": [c.get("name") for c in (sheet.base_col_schema or [])],
    }


# ── Windowed read (Slice 1) ──────────────────────────────────────────────────

@router.get("/{sheet_id}/rows")
async def get_sheet_rows(
    sheet_id: UUID,
    start: int = 0,
    count: int = 200,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Rows (start, start+count] by `__rowid`, for the windowed renderer.

    Cost tracks the window, not the sheet: a 50-row band costs the same at row
    99,950 as at row 0. This is what lets Univer declare a 100k-row grid while
    only ever holding ~2k rows of cellData.
    """
    result = await db.execute(
        select(Sheet).where(Sheet.id == sheet_id, Sheet.user_id == current_user.id)
    )
    sheet = result.scalars().first()
    if not sheet:
        raise HTTPException(status_code=404, detail="Sheet not found")

    if not sheet.base_file_url:
        raise HTTPException(status_code=410, detail="Base file is no longer available")

    deltas = await get_deltas(db, sheet.id)
    try:
        # DuckDB read is blocking; keep it off the event loop. read_window
        # applies deltas and returns the CURRENT total_rows.
        window = await asyncio.to_thread(
            read_window, sheet.base_file_url, deltas, start, count
        )
    except FileNotFoundError:
        raise HTTPException(status_code=410, detail="Base file is no longer available")
    except ValueError as e:
        raise HTTPException(status_code=500, detail=str(e))

    return window


# ── Writes on base-file sheets (Slice 3): SQL -> set-based delta ──────────────

class SheetWriteRequest(BaseModel):
    action: str
    params: dict
    dry_run: bool = False  # True = compute the affected count WITHOUT committing


async def _base_sheet_or_404(sheet_id: UUID, user: User, db: AsyncSession) -> Sheet:
    result = await db.execute(
        select(Sheet).where(Sheet.id == sheet_id, Sheet.user_id == user.id)
    )
    sheet = result.scalars().first()
    if not sheet:
        raise HTTPException(status_code=404, detail="Sheet not found")
    if not sheet.base_file_url:
        raise HTTPException(status_code=410, detail="Base file is no longer available")
    return sheet


@router.post("/{sheet_id}/write")
async def sheet_write(
    sheet_id: UUID,
    body: SheetWriteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Apply (or preview) one data-write action as a delta. dry_run returns the
    affected-row count without committing — the pre-commit guardrail."""
    sheet = await _base_sheet_or_404(sheet_id, current_user, db)
    headers = [c.get("name") for c in (sheet.base_col_schema or [])]
    deltas = await get_deltas(db, sheet.id)

    con, columns, _meta = await asyncio.to_thread(
        get_base_projection, sheet.base_file_url, headers, sheet.name, deltas
    )
    try:
        entries, count = await asyncio.to_thread(
            compute_write, con, columns, body.action, body.params
        )
    except WriteError as e:
        raise HTTPException(status_code=400, detail=str(e))

    summary = next((e["summary"] for e in entries if e.get("summary")), None)
    if body.dry_run:
        return {"dry_run": True, "count": count, "summary": summary}

    batch_id = await append_deltas(db, sheet.id, entries)
    await db.commit()
    return {"committed": True, "count": count, "summary": summary, "batch_id": str(batch_id)}


@router.post("/{sheet_id}/undo")
async def sheet_undo(
    sheet_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Undo the most recent write batch (delete its deltas). Truth = base +
    remaining deltas, so this exactly restores the prior state."""
    sheet = await _base_sheet_or_404(sheet_id, current_user, db)
    reverted = await revert_last_batch(db, sheet.id)
    if reverted is None:
        raise HTTPException(status_code=400, detail="Nothing to undo")
    await db.commit()
    return {"undone": True, "summary": reverted.get("summary")}


# ── Agentic layer (Slice 5): plan -> approve -> execute ──────────────────────
#
# Separate from POST /api/ai/chat on purpose. A reactive turn answers ONE
# question and must stay fast; this drives an open-ended goal across several
# steps and is allowed to be slow. Mixing them would make every question pay an
# agent's latency.
#
# Two endpoints because approval is STATELESS: the run pauses, we hand the
# caller everything needed to resume (`conversation`), and they hand it back.
# Nothing about the paused run is held server-side between the calls.

class AgentStartRequest(BaseModel):
    goal: str


class AgentResumeRequest(BaseModel):
    # approval_id -> keep (True) or skip (False). A step the user deleted from
    # the plan is simply False; the agent is told and carries on with the rest.
    approvals: dict[str, bool]
    conversation: list[dict]
    # Counts measured before the pause, echoed back so an approved write does
    # not re-run its execute-and-rollback. Advisory: if absent, it is recomputed.
    counted: dict[str, list] = {}


@router.post("/{sheet_id}/agent")
async def sheet_agent_start(
    sheet_id: UUID,
    body: AgentStartRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Begin an open-ended goal. Returns either an answer, or the writes the
    agent wants to make WITH measured row counts, awaiting approval."""
    sheet = await _base_sheet_or_404(sheet_id, current_user, db)
    headers = [c.get("name") for c in (sheet.base_col_schema or [])]
    try:
        return await sheet_agent.start(
            body.goal,
            sheet_id=sheet.id,
            base_file_url=sheet.base_file_url,
            headers=headers,
            sheet_name=sheet.name or "Sheet",
            db=db,
        )
    except Exception as e:
        logger.exception("agent run failed")
        raise HTTPException(status_code=502, detail=f"Agent run failed: {e}")


@router.post("/{sheet_id}/agent/resume")
async def sheet_agent_resume(
    sheet_id: UUID,
    body: AgentResumeRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Continue a paused run once the user has approved or skipped each write."""
    sheet = await _base_sheet_or_404(sheet_id, current_user, db)
    headers = [c.get("name") for c in (sheet.base_col_schema or [])]
    counted = {k: tuple(v) for k, v in (body.counted or {}).items() if len(v) == 3}
    try:
        return await sheet_agent.resume(
            body.approvals,
            body.conversation,
            sheet_id=sheet.id,
            base_file_url=sheet.base_file_url,
            headers=headers,
            sheet_name=sheet.name or "Sheet",
            db=db,
            counted=counted,
        )
    except Exception as e:
        logger.exception("agent resume failed")
        raise HTTPException(status_code=502, detail=f"Agent resume failed: {e}")


def _sse(event: dict) -> str:
    """One server-sent event. The blank line after the payload is what tells the
    browser the event is complete — omit it and nothing is delivered."""
    return "data: " + json.dumps(event) + "\n\n"


@router.post("/{sheet_id}/agent/stream")
async def sheet_agent_stream(
    sheet_id: UUID,
    body: AgentStartRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Same as POST /agent, but reports progress while it works.

    A goal takes several model calls. Returning nothing until the last one
    finishes makes a working run indistinguishable from a hung one — which is
    the whole reason this exists, not the streaming of prose.

    Server-sent events. Each line is one of ours: {"type": "step"|"step_failed"
    |"done"|"error"}. `done` carries the same AgentTurn the non-streaming
    endpoint returns, so the client has one shape to handle either way.
    """
    sheet = await _base_sheet_or_404(sheet_id, current_user, db)
    headers = [c.get("name") for c in (sheet.base_col_schema or [])]

    async def events():
        try:
            async for ev in sheet_agent.stream(
                body.goal,
                sheet_id=sheet.id,
                base_file_url=sheet.base_file_url,
                headers=headers,
                sheet_name=sheet.name or "Sheet",
                db=db,
            ):
                yield _sse(ev)
        except Exception as e:                    # a failure must not just stop
            logger.exception("agent stream failed")
            yield _sse({"type": "error", "detail": str(e)})

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        # Without this a proxy will buffer the whole response and the streaming
        # is silently undone.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _discard(path: str) -> None:
    """Best-effort cleanup of an exported temp file. A failure here must not
    surface to the user — they already have their download."""
    try:
        os.remove(path)
    except OSError:
        logger.warning("could not remove export temp file %s", path)


# ── Export ───────────────────────────────────────────────────────────────────

@router.get("/{sheet_id}/export")
async def sheet_export(
    sheet_id: UUID,
    background: BackgroundTasks,
    format: str = "xlsx",
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Download the sheet's CURRENT state as .xlsx or .csv.

    The other half of "clean my messy file": a cleaning tool that cannot hand
    the data back is one users cannot commit to. Values are exported exactly as
    stored, so an identifier like "007" leaves as "007" rather than as 7.
    """
    sheet = await _base_sheet_or_404(sheet_id, current_user, db)
    deltas = await get_deltas(db, sheet.id)
    try:
        # Building the file is CPU-bound and multi-second on a large sheet;
        # holding the event loop would stall every other request on this worker.
        path = await asyncio.to_thread(
            export_sheet, sheet.base_file_url, deltas, format
        )
    except ExportError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(status_code=410, detail="Base file is no longer available")

    spec = FORMATS[format.lower()]
    # Deleted after the response is sent, not before — the file is still being
    # streamed when this handler returns.
    background.add_task(_discard, path)
    return FileResponse(
        path,
        media_type=spec["media"],
        filename=safe_filename(sheet.name or "sheet", spec["ext"]),
    )
