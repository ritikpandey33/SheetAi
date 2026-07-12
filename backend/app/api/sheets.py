from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from uuid import UUID

from app.db.session import get_db
from app.db.models import Sheet, User, Project, SheetVersion
from app.db.version_utils import create_sheet_version
from app.api.auth import get_current_user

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
        "sheet_data": sheet.sheet_data,
        "project_id": str(sheet.project_id)
    }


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

    # 2. Load the version — must belong to THIS sheet (security check)
    try:
        version_uuid = UUID(body.version_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid version id")
    version_result = await db.execute(
        select(SheetVersion).where(
            SheetVersion.id == version_uuid,
            SheetVersion.sheet_id == sheet_id,  # ← cross-sheet restore blocked
        )
    )
    version = version_result.scalars().first()
    if not version:
        raise HTTPException(
            status_code=404,
            detail="Version not found or does not belong to this sheet",
        )

    # 3. Snapshot the CURRENT state before overwriting it — this is what
    # makes undo reversible. Without it, restoring to an old checkpoint
    # permanently destroys everything after it (and the workbook hot-swap
    # wipes Univer's in-memory Ctrl+Z stack too).
    redo_version = await create_sheet_version(db, sheet, message_id=None)

    # 4. Overwrite current sheet_data with the snapshot
    sheet.sheet_data = version.sheet_data
    await db.commit()

    return {
        "status": "restored",
        "version_id": str(version.id),
        # Restore THIS to get back the state that existed before the undo
        "redo_version_id": str(redo_version.id) if redo_version else None,
    }
