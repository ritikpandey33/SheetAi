from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from uuid import UUID

from app.db.session import get_db
from app.db.models import Sheet, User, Project, SheetVersion
from app.api.auth import get_current_user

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
    """Autosave: update sheet_data after AI actions are executed."""
    result = await db.execute(
        select(Sheet).where(Sheet.id == sheet_id, Sheet.user_id == current_user.id)
    )
    sheet = result.scalars().first()

    if not sheet:
        raise HTTPException(status_code=404, detail="Sheet not found")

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
    version_result = await db.execute(
        select(SheetVersion).where(
            SheetVersion.id == body.version_id,
            SheetVersion.sheet_id == sheet_id,  # ← cross-sheet restore blocked
        )
    )
    version = version_result.scalars().first()
    if not version:
        raise HTTPException(
            status_code=404,
            detail="Version not found or does not belong to this sheet",
        )

    # 3. Overwrite current sheet_data with the snapshot
    sheet.sheet_data = version.sheet_data
    await db.commit()

    return {"status": "restored", "version_id": str(version.id)}
