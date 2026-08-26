import asyncio
import logging
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from uuid import UUID

from app.db.session import get_db
from app.db.models import Sheet, User, Project
from app.db.delta_log import get_deltas, append_deltas, revert_last_batch
from app.files.base_reader import read_window
from app.ai.projection import get_base_projection
from app.ai.sheet_writes import compute_write, WriteError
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


