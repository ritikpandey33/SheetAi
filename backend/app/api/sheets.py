import asyncio
import logging
import time
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from uuid import UUID

from app.db.session import get_db
from app.db.models import Sheet, User, Project, SheetVersion
from app.db.sheet_delta import SheetVersionCorruptError
from app.db.version_utils import create_sheet_version, materialize_version
from app.db.delta_log import get_deltas, append_deltas, revert_last_batch
from app.files.base_reader import read_window
from app.ai.projection import get_base_projection
from app.ai.sheet_writes import compute_write, WriteError
from app.api.auth import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter()

# Manual-edit checkpoints: at most one snapshot per this interval, so a long
# typing session leaves recoverable history without exploding storage.
MANUAL_CHECKPOINT_INTERVAL = timedelta(minutes=10)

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
        "sheet_data": sheet.sheet_data,          # NULL for base-file sheets
        "project_id": str(sheet.project_id),
        # The client branches on storage_mode: "blob" loads sheet_data as today,
        # "base_file" mounts the windowed renderer using row_count/columns and
        # pulls rows from GET /{id}/rows.
        "storage_mode": sheet.storage_mode or "blob",
        "base_row_count": sheet.base_row_count,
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

    if (sheet.storage_mode or "blob") != "base_file" or not sheet.base_file_url:
        raise HTTPException(
            status_code=400,
            detail="This sheet is not stored as a base file; read sheet_data instead.",
        )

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
    if (sheet.storage_mode or "blob") != "base_file" or not sheet.base_file_url:
        raise HTTPException(status_code=400, detail="Not a base-file sheet")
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


class SheetPatchRequest(BaseModel):
    sheet_data: dict


@router.patch("/{sheet_id}")
async def patch_sheet(
    sheet_id: UUID,
    body: SheetPatchRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Autosave: update sheet_data after AI actions or manual edits."""
    result = await db.execute(
        select(Sheet).where(Sheet.id == sheet_id, Sheet.user_id == current_user.id)
    )
    sheet = result.scalars().first()

    if not sheet:
        raise HTTPException(status_code=404, detail="Sheet not found")

    # Throttled manual-edit checkpoint: before overwriting, snapshot the
    # OUTGOING state if the newest version is older than the interval. AI
    # changes already snapshot per-message in ai.py; this covers the manual
    # editing sessions in between, so a chat-revert can never destroy more
    # than <interval> of typed work.
    if sheet.sheet_data and body.sheet_data != sheet.sheet_data:
        latest_result = await db.execute(
            select(func.max(SheetVersion.created_at)).where(
                SheetVersion.sheet_id == sheet.id
            )
        )
        latest = latest_result.scalar()
        if latest is None or datetime.utcnow() - latest > MANUAL_CHECKPOINT_INTERVAL:
            await create_sheet_version(db, sheet, message_id=None)

    sheet.sheet_data = body.sheet_data
    await db.commit()
    return {"status": "saved"}


# ── Restore from SheetVersion (Undo to this point) ───────────────────────────

class RestoreRequest(BaseModel):
    version_id: str


@router.post("/{sheet_id}/restore")
async def restore_sheet_version(
    sheet_id: UUID,
    body: RestoreRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Restore the sheet to a saved SheetVersion snapshot.
    The version MUST belong to this sheet (prevents cross-sheet restore).
    """
    # 1. Verify sheet ownership
    sheet_result = await db.execute(
        select(Sheet).where(Sheet.id == sheet_id, Sheet.user_id == current_user.id)
    )
    sheet = sheet_result.scalars().first()
    if not sheet:
        raise HTTPException(status_code=404, detail="Sheet not found")

    # 2. Verify the version exists and belongs to THIS sheet (security
    # check) — id-only select, the multi-MB payload stays in the database.
    try:
        version_uuid = UUID(body.version_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid version id")
    version_result = await db.execute(
        select(SheetVersion.id).where(
            SheetVersion.id == version_uuid,
            SheetVersion.sheet_id == sheet_id,  # ← cross-sheet restore blocked
        )
    )
    if version_result.first() is None:
        raise HTTPException(
            status_code=404,
            detail="Version not found or does not belong to this sheet",
        )

    # 3. Snapshot the CURRENT state before overwriting it — this is what
    # makes undo reversible. Without it, restoring to an old checkpoint
    # permanently destroys everything after it (and the workbook hot-swap
    # wipes Univer's in-memory Ctrl+Z stack too).
    t0 = time.perf_counter()
    redo_version = await create_sheet_version(db, sheet, message_id=None)
    t1 = time.perf_counter()

    # 4. Materialize the version (full snapshots return as-is; deltas are
    # reconstructed from their checkpoint chain, checksum-verified). A
    # corrupt chain FAILS the request — nothing is committed, the sheet
    # keeps its current state, and we never silently restore wrong data.
    try:
        restored_state = await materialize_version(db, version_uuid)
    except SheetVersionCorruptError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Version history is corrupted; restore refused: {exc}",
        )
    t2 = time.perf_counter()

    sheet.sheet_data = restored_state
    await db.commit()
    logger.info(
        "restore sheet=%s version=%s: redo-snapshot %.0fms, materialize %.0fms, commit %.0fms",
        sheet_id, version_uuid,
        (t1 - t0) * 1000, (t2 - t1) * 1000, (time.perf_counter() - t2) * 1000,
    )

    return {
        "status": "restored",
        "version_id": str(version_uuid),
        # Restore THIS to get back the state that existed before the undo
        "redo_version_id": str(redo_version.id) if redo_version else None,
        # The restored state itself — saves the client a follow-up GET
        # round-trip (gzip middleware keeps the payload small on the wire)
        "sheet_data": restored_state,
    }
