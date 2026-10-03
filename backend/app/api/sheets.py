import asyncio
import time
import json
import logging
import os
import shutil
import tempfile
import uuid
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File as FastAPIFile,
    HTTPException,
    UploadFile,
)
from fastapi.responses import StreamingResponse, FileResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from uuid import UUID

from app.db.session import get_db
from app.db.models import Sheet, SheetAttachment, User, Project
from app.db.delta_log import get_deltas, append_deltas, revert_last_batch
from app.files.base_reader import read_window
from app.files.export import export_sheet, safe_filename, FORMATS, ExportError
from app.files.attachments import (
    attachment_file_key,
    get_sheet_attachments,
    table_name_from_filename,
)
from app.files.base_store import get_base_file_store
from app.files.ingest import ingest_csv_to_base, ingest_xlsx_to_base
from app.db.cleanup import release_base_file
from app.ai import projection
from app.ai.projection import get_base_projection
from app.ai.scan import scan_sheet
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
        # Extra tables attached to this sheet. Returned here so the grid can
        # show them without a second round trip on every load.
        "attachments": [_attachment_view(r) for r in (
            await db.execute(
                select(SheetAttachment)
                .where(SheetAttachment.sheet_id == sheet.id)
                .order_by(SheetAttachment.created_at)
            )
        ).scalars().all()],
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
            read_window, sheet.base_file_url, deltas, start, count,
            await get_sheet_attachments(db, sheet.id),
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
        get_base_projection, sheet.base_file_url, headers, sheet.name, deltas,
        await get_sheet_attachments(db, sheet.id),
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
    if reverted.get("files"):
        # The batch was a workflow run landing its rows. The run must stop
        # claiming they are in this sheet, and its Parquet has no reader left.
        from app.api.workflow_runs import note_batch_reverted
        await note_batch_reverted(db, current_user.id, reverted["batch_id"])
    await db.commit()
    for url in reverted.get("files", []):
        release_base_file(url)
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
            attachments=await get_sheet_attachments(db, sheet.id),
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
            attachments=await get_sheet_attachments(db, sheet.id),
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
    attachments = await get_sheet_attachments(db, sheet.id)

    async def events():
        try:
            async for ev in sheet_agent.stream(
                body.goal,
                sheet_id=sheet.id,
                base_file_url=sheet.base_file_url,
                headers=headers,
                sheet_name=sheet.name or "Sheet",
                db=db,
                attachments=attachments,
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
            export_sheet, sheet.base_file_url, deltas, format,
            attachments=await get_sheet_attachments(db, sheet.id),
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


# ── Attachments: a second queryable table on a sheet ─────────────────────────
#
# See app/files/attachments.py for why these exist and why they are read-only.


def _attachment_view(row: SheetAttachment) -> dict:
    return {
        "id": str(row.id),
        "table_name": row.table_name,
        "filename": row.original_filename,
        "row_count": row.row_count,
        "columns": [c.get("name") for c in (row.col_schema or [])],
    }


async def _claim_table_name(db: AsyncSession, sheet_id: UUID, filename: str) -> str:
    taken = set(
        (
            await db.execute(
                select(SheetAttachment.table_name).where(
                    SheetAttachment.sheet_id == sheet_id
                )
            )
        ).scalars().all()
    )
    return table_name_from_filename(filename, taken)


async def _store_attachment(
    db: AsyncSession,
    sheet: Sheet,
    user: User,
    filename: str,
    build,
) -> dict:
    """Shared tail of both upload paths: ingest -> publish -> row.

    `build(dest_path)` writes the Parquet and returns the ingest info dict. The
    two callers differ only in where the rows come from (a raw CSV, or a
    workbook the browser parsed), so only that part is passed in.
    """
    attachment_id = uuid.uuid4()
    tmp = os.path.join(tempfile.gettempdir(), f"attach_{attachment_id.hex}.parquet")
    try:
        info = await asyncio.to_thread(build, tmp)
        url = await asyncio.to_thread(
            get_base_file_store().put, tmp, attachment_file_key(attachment_id)
        )
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

    row = SheetAttachment(
        id=attachment_id,
        sheet_id=sheet.id,
        user_id=user.id,
        table_name=await _claim_table_name(db, sheet.id, filename),
        original_filename=filename,
        base_file_url=url,
        col_schema=info["columns"],
        row_count=info["row_count"],
    )
    db.add(row)
    await db.commit()
    return _attachment_view(row)


@router.get("/{sheet_id}/attachments")
async def list_attachments(
    sheet_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    sheet = await _base_sheet_or_404(sheet_id, current_user, db)
    rows = (
        await db.execute(
            select(SheetAttachment)
            .where(SheetAttachment.sheet_id == sheet.id)
            .order_by(SheetAttachment.created_at)
        )
    ).scalars().all()
    return {"attachments": [_attachment_view(r) for r in rows]}


@router.post("/{sheet_id}/attachments")
async def add_attachment(
    sheet_id: UUID,
    file: UploadFile = FastAPIFile(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Attach a .csv/.xlsx/.xls as a second table.

    The raw file is streamed and read server-side — the same road a sheet
    import takes, with the reader chosen by extension.
    """
    sheet = await _base_sheet_or_404(sheet_id, current_user, db)
    filename = file.filename or "attachment.csv"
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    reader = {"csv": ingest_csv_to_base, "xlsx": ingest_xlsx_to_base,
              "xls": ingest_xlsx_to_base}.get(ext)
    if reader is None:
        raise HTTPException(
            status_code=400, detail="Attach a .csv, .xlsx or .xls file"
        )

    src = os.path.join(tempfile.gettempdir(), f"attach_src_{uuid.uuid4().hex}.{ext}")
    with open(src, "wb") as out:
        shutil.copyfileobj(file.file, out)
    try:
        result = await _store_attachment(
            db, sheet, current_user, filename,
            lambda dest: reader(os.path.abspath(src), os.path.abspath(dest)),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("attachment ingest failed")
        raise HTTPException(status_code=400, detail=f"Could not read that file: {e}")
    finally:
        if os.path.exists(src):
            try:
                os.remove(src)
            except OSError:
                pass

    # The cached projection has no such table yet. Dropping it here means the
    # very next question rebuilds WITH the attachment, instead of the model
    # being told a file it can see in the UI does not exist.
    projection.evict(sheet.base_file_url)
    return result


@router.delete("/{sheet_id}/attachments/{attachment_id}")
async def delete_attachment(
    sheet_id: UUID,
    attachment_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    sheet = await _base_sheet_or_404(sheet_id, current_user, db)
    row = (
        await db.execute(
            select(SheetAttachment).where(
                SheetAttachment.id == attachment_id,
                SheetAttachment.sheet_id == sheet.id,
            )
        )
    ).scalars().first()
    if not row:
        raise HTTPException(status_code=404, detail="Attachment not found")

    from app.files.attachments import deltas_reading_table
    users = deltas_reading_table(await get_deltas(db, sheet.id), row.table_name)
    if users:
        raise HTTPException(
            status_code=409,
            detail=f"{users} change(s) on this sheet used {row.original_filename}, and "
                   "the sheet needs it to rebuild them. Undo those changes before "
                   "removing it.",
        )

    url = row.base_file_url
    await db.delete(row)
    await db.commit()
    release_base_file(url)
    projection.evict(sheet.base_file_url)
    return {"deleted": True}


# ── Scan: what is wrong with this sheet ──────────────────────────────────────

@router.get("/{sheet_id}/scan")
async def scan_sheet_endpoint(
    sheet_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Deterministic findings about the sheet's current state.

    No model is called: an NPI either passes its check digit or it does not.
    That is what makes the counts exact and the whole report free to run on
    every load, and it is why this can be the first thing a user sees instead
    of a blank chat box.
    """
    sheet = await _base_sheet_or_404(sheet_id, current_user, db)
    headers = [c.get("name") for c in (sheet.base_col_schema or [])]
    deltas = await get_deltas(db, sheet.id)
    attachments = await get_sheet_attachments(db, sheet.id)

    def run():
        t0 = time.perf_counter()
        con, columns, meta = get_base_projection(
            sheet.base_file_url, headers, sheet.name, deltas, attachments
        )
        t1 = time.perf_counter()
        out = scan_sheet(con, columns, meta)
        # Logged every time: a scan that took minutes in the browser could not
        # be explained afterwards because nothing recorded how long it took.
        print(f"[scan] {sheet.name!r}: projection {t1 - t0:.2f}s, "
              f"scan {time.perf_counter() - t1:.2f}s, {len(out['findings'])} finding(s)")
        return out

    try:
        # Scans a column at a time over the whole sheet; measured at 0.2-0.7s
        # on real files, which is far too long to hold the event loop.
        return await asyncio.to_thread(run)
    except FileNotFoundError:
        raise HTTPException(status_code=410, detail="Base file is no longer available")
    except Exception as e:
        logger.exception("scan failed")
        raise HTTPException(status_code=500, detail=f"Scan failed: {e}")
