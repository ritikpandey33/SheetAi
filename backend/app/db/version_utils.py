"""
Shared SheetVersion creation with the 50-per-sheet retention cap.
Used by: ai.py (pre-AI-change snapshot), sheets.py restore (pre-restore
snapshot → makes undo redoable), sheets.py PATCH (throttled manual-edit
checkpoints).
"""
import uuid
from typing import Optional

from sqlalchemy import func
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Sheet, SheetVersion

MAX_VERSIONS_PER_SHEET = 50


async def create_sheet_version(
    db: AsyncSession,
    sheet: Sheet,
    message_id: Optional[uuid.UUID] = None,
) -> Optional[SheetVersion]:
    """Snapshot the sheet's CURRENT sheet_data as a SheetVersion.

    Enforces the retention cap (oldest evicted). Returns the new version
    (flushed, not committed) or None if the sheet has no data to snapshot.
    """
    if not sheet.sheet_data:
        return None

    count_result = await db.execute(
        select(func.count(SheetVersion.id)).where(SheetVersion.sheet_id == sheet.id)
    )
    count = count_result.scalar() or 0

    if count >= MAX_VERSIONS_PER_SHEET:
        oldest_result = await db.execute(
            select(SheetVersion)
            .where(SheetVersion.sheet_id == sheet.id)
            .order_by(SheetVersion.created_at.asc())
            .limit(count - (MAX_VERSIONS_PER_SHEET - 1))
        )
        for old_version in oldest_result.scalars().all():
            await db.delete(old_version)

    version = SheetVersion(
        id=uuid.uuid4(),
        sheet_id=sheet.id,
        message_id=message_id,
        sheet_data=sheet.sheet_data,
    )
    db.add(version)
    await db.flush()
    return version
