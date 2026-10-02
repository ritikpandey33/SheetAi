"""
Async access to the append-only delta log.

Truth for a base-file sheet = the immutable base + these deltas replayed in
`seq` order. This module is the only writer/reader of `sheet_deltas`; the replay
itself lives in `projection.py` (it needs DuckDB), and callers pass the fetched
deltas into it.

Undo is a delete, not an inverse op: because the base never changes, dropping
the last batch and replaying base + the remaining deltas reproduces the exact
prior state. No "before" image is stored.
"""
from __future__ import annotations

import uuid
from typing import Any, Optional

from sqlalchemy import delete as sa_delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SheetDelta


async def get_deltas(db: AsyncSession, sheet_id: uuid.UUID) -> list[dict]:
    """All active deltas for a sheet, in replay order. Plain dicts so the sync
    projection layer (run in a thread) never touches the ORM/session."""
    result = await db.execute(
        select(SheetDelta)
        .where(SheetDelta.sheet_id == sheet_id)
        .order_by(SheetDelta.seq)
    )
    return [
        {"seq": d.seq, "op": d.op, "payload": d.payload, "batch_id": str(d.batch_id)}
        for d in result.scalars().all()
    ]


async def delta_version(db: AsyncSession, sheet_id: uuid.UUID) -> int:
    """max(seq) for the sheet, or 0. Used as the projection cache key so a new
    delta invalidates the cached DuckDB build."""
    result = await db.execute(
        select(func.max(SheetDelta.seq)).where(SheetDelta.sheet_id == sheet_id)
    )
    return int(result.scalar() or 0)


async def append_deltas(
    db: AsyncSession,
    sheet_id: uuid.UUID,
    entries: list[dict],
    *,
    batch_id: Optional[uuid.UUID] = None,
) -> uuid.UUID:
    """Append one or more deltas as a single batch. Each entry is
    {op, payload, summary?}. Returns the batch_id.

    seq is assigned monotonically from the current max. The whole batch shares
    one batch_id so undo reverts it as a unit.
    """
    batch_id = batch_id or uuid.uuid4()
    base_seq = await delta_version(db, sheet_id)
    for i, e in enumerate(entries, start=1):
        db.add(
            SheetDelta(
                id=uuid.uuid4(),
                sheet_id=sheet_id,
                seq=base_seq + i,
                batch_id=batch_id,
                op=e["op"],
                payload=e["payload"],
                summary=e.get("summary"),
            )
        )
    await db.flush()
    return batch_id


async def last_batch(db: AsyncSession, sheet_id: uuid.UUID) -> Optional[dict]:
    """The most recent batch (by max seq): {batch_id, summary, seqs}."""
    result = await db.execute(
        select(SheetDelta)
        .where(SheetDelta.sheet_id == sheet_id)
        .order_by(SheetDelta.seq.desc())
        .limit(1)
    )
    newest = result.scalars().first()
    if newest is None:
        return None
    rows = await db.execute(
        select(SheetDelta).where(
            SheetDelta.sheet_id == sheet_id,
            SheetDelta.batch_id == newest.batch_id,
        )
    )
    deltas = rows.scalars().all()
    return {
        "batch_id": str(newest.batch_id),
        "summary": newest.summary,
        "count": len(deltas),
        # Parquet files this batch's `insert_file` deltas point at. Once the
        # batch is reverted nothing references them, so the caller releases
        # them — AFTER it commits, never before.
        "files": [
            (d.payload or {}).get("url") for d in deltas
            if d.op == "insert_file" and (d.payload or {}).get("url")
        ],
    }


async def revert_last_batch(db: AsyncSession, sheet_id: uuid.UUID) -> Optional[dict]:
    """Undo: hard-delete the most recent batch's deltas. Returns the reverted
    batch info, or None if there was nothing to undo. Replay of base + the
    remaining deltas yields the prior state."""
    batch = await last_batch(db, sheet_id)
    if batch is None:
        return None
    await db.execute(
        sa_delete(SheetDelta).where(
            SheetDelta.sheet_id == sheet_id,
            SheetDelta.batch_id == uuid.UUID(batch["batch_id"]),
        )
    )
    await db.flush()
    return batch
