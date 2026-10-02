"""
Deleting a sheet, a file, or a project — completely.

A sheet is not one row. It is a row plus its delta log, its chat history, its
export records, a Parquet base file on disk, and two cached DuckDB connections
holding that Parquet open. Delete only the row and you leave every one of those
behind: the log and the chats are orphaned rows that no query will ever reach
again, and the base file is a permanent leak the size of the user's data.

Two things here are not obvious and both were the reason this module exists
rather than a `cascade="all, delete-orphan"` on the relationships:

1. **The caches must be evicted BEFORE the file is removed.** DuckDB keeps the
   Parquet open, and on Windows an open handle makes `os.remove` fail outright
   — so on the platform this is developed on, skipping eviction doesn't leak
   quietly, it raises.

2. **ORM cascade cannot be used on this stack.** Deleting a parent makes
   SQLAlchemy load its children to cascade, and a lazy load inside an async
   session raises `MissingGreenlet`. Bulk `DELETE ... WHERE` statements issue
   one statement per table and never load anything, which is both correct here
   and dramatically cheaper on a sheet with 10k deltas.

Order matters: children before parents, or the foreign keys reject it.
"""
from __future__ import annotations

import logging
import os

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import projection
from app.db.models import (
    ChatMessage,
    ChatSession,
    Export,
    File,
    Project,
    Sheet,
    SheetAttachment,
    SheetDelta,
    WorkflowRun,
)
from app.files import base_reader
from app.files.base_store import get_base_file_store

logger = logging.getLogger(__name__)


def release_base_file(base_file_url: str | None) -> None:
    """Drop a base file and everything holding it open.

    Best-effort on purpose: a base file that cannot be removed is disk we can
    reclaim later, but a delete that fails halfway leaves the user staring at a
    sheet they have already been told is gone.
    """
    if not base_file_url:
        return
    # Eviction first — see the module docstring. These close the DuckDB
    # connections; without that the remove below fails on Windows.
    projection.evict(base_file_url)
    base_reader.evict(base_file_url)
    try:
        get_base_file_store().delete(base_file_url)
    except Exception:                                   # noqa: BLE001
        logger.warning("could not delete base file %s", base_file_url, exc_info=True)


def release_upload(storage_url: str | None) -> None:
    """Drop the originally uploaded file from disk, if it is still there.

    Most uploads are already removed by the parse task, and a CSV imported
    straight to a base file stores the base URL here rather than a path — so
    the common case is that there is nothing to remove. Absence is normal, not
    an error. (A `local://…` URL simply never exists as a path, which is why
    passing one here is harmless; the base file itself is released separately.)
    """
    if not storage_url:
        return
    try:
        if os.path.exists(storage_url):
            os.remove(storage_url)
    except OSError:
        logger.warning("could not delete upload %s", storage_url, exc_info=True)


async def purge_sheets(db: AsyncSession, sheets: list[Sheet]) -> None:
    """Delete sheets with their deltas, chats, exports and base files.

    Does NOT commit — the caller owns the transaction, so a sheet delete and
    the file delete around it either both land or neither does.
    """
    if not sheets:
        return
    sheet_ids = [s.id for s in sheets]

    # Chat messages are two levels down and have no FK to the sheet, so they
    # have to be found through their sessions before those sessions go.
    session_ids = (
        await db.execute(select(ChatSession.id).where(ChatSession.sheet_id.in_(sheet_ids)))
    ).scalars().all()
    if session_ids:
        await db.execute(delete(ChatMessage).where(ChatMessage.session_id.in_(session_ids)))
        await db.execute(delete(ChatSession).where(ChatSession.id.in_(session_ids)))

    # Attachments own a Parquet file each, so they are read before they are
    # deleted — the rows are what say which files to release.
    attachments = (
        await db.execute(
            select(SheetAttachment).where(SheetAttachment.sheet_id.in_(sheet_ids))
        )
    ).scalars().all()

    # A landed workflow run keeps its rows in a Parquet of its own, referenced
    # only from an `insert_file` delta — so, like attachments, the deltas have
    # to be read before they are deleted or those files leak for good.
    landing_urls = [
        (payload or {}).get("url")
        for payload in (
            await db.execute(
                select(SheetDelta.payload).where(
                    SheetDelta.sheet_id.in_(sheet_ids),
                    SheetDelta.op == "insert_file",
                )
            )
        ).scalars().all()
    ]

    # A run whose staging sheet is going has nothing left to land or review.
    await db.execute(
        delete(WorkflowRun).where(WorkflowRun.staging_sheet_id.in_(sheet_ids))
    )

    await db.execute(delete(SheetDelta).where(SheetDelta.sheet_id.in_(sheet_ids)))
    await db.execute(delete(Export).where(Export.sheet_id.in_(sheet_ids)))
    await db.execute(
        delete(SheetAttachment).where(SheetAttachment.sheet_id.in_(sheet_ids))
    )
    await db.execute(delete(Sheet).where(Sheet.id.in_(sheet_ids)))

    for a in attachments:
        release_base_file(a.base_file_url)
    for url in landing_urls:
        release_base_file(url)
    for sheet in sheets:
        release_base_file(sheet.base_file_url)


async def purge_file(db: AsyncSession, file: File) -> int:
    """Delete a file and every sheet built from it. Returns the sheet count.

    In the sidebar a file IS its sheet — that is the row the user clicks to open
    their data. Deleting the file row while leaving the sheet would strand the
    data somewhere with no way to reach it, which is worse than not deleting.
    """
    sheets = (
        await db.execute(select(Sheet).where(Sheet.file_id == file.id))
    ).scalars().all()
    await purge_sheets(db, list(sheets))

    # Chat sessions scoped to the project rather than a sheet (sheet_id NULL)
    # are left alone: they belong to the project, not to this file.
    await db.execute(delete(File).where(File.id == file.id))
    release_upload(file.storage_url)
    return len(sheets)


async def purge_project(db: AsyncSession, project: Project) -> None:
    """Delete a project and everything under it."""
    sheets = (
        await db.execute(select(Sheet).where(Sheet.project_id == project.id))
    ).scalars().all()
    await purge_sheets(db, list(sheets))

    files = (
        await db.execute(select(File).where(File.project_id == project.id))
    ).scalars().all()
    for f in files:
        release_upload(f.storage_url)
    await db.execute(delete(File).where(File.project_id == project.id))

    # Project-level chats (sheet_id NULL) would otherwise survive their project.
    session_ids = (
        await db.execute(select(ChatSession.id).where(ChatSession.project_id == project.id))
    ).scalars().all()
    if session_ids:
        await db.execute(delete(ChatMessage).where(ChatMessage.session_id.in_(session_ids)))
        await db.execute(delete(ChatSession).where(ChatSession.id.in_(session_ids)))

    await db.execute(delete(Project).where(Project.id == project.id))
