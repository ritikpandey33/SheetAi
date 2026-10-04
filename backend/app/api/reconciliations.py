"""
Reconciliations: a saved comparison of two sheets, run whenever it is opened.

Stored as a Workflow of kind "reconcile" - it is a named, repeatable job over
the user's sheets like the others, and needs no table of its own:
  source = {a_sheet_id, b_sheet_id, keys: [[a col, b col]], compare: [[a col, b col]],
            last: {at, counts}}

The result is not stored. It is computed from both sheets as they are now
(`ai/reconcile.py`), so it can never describe data that has since changed;
only the last run's counts are kept, for the list.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import pipeline as pl
from app.ai.reconcile import ReconcileError, reconcile
from app.api.auth import get_current_user
from app.db.delta_log import get_deltas
from app.db.models import Sheet, User, Workflow
from app.db.session import get_db
from app.files.attachments import get_sheet_attachments

router = APIRouter()
KIND = "reconcile"


class ReconciliationBody(BaseModel):
    name: str
    a_sheet_id: str
    b_sheet_id: str
    # [[column in A, column in B], ...]
    keys: list[list[str]]
    compare: list[list[str]] = []


async def _sheets(db: AsyncSession, user: User, ids: list[str]) -> dict[str, Sheet]:
    rows = (await db.execute(
        select(Sheet).where(Sheet.user_id == user.id, Sheet.id.in_([UUID(i) for i in ids]))
    )).scalars().all()
    return {str(s.id): s for s in rows}


def _side(sheet: Optional[Sheet]) -> Optional[dict]:
    if sheet is None:
        return None
    return {"sheet_id": str(sheet.id), "name": sheet.name, "project_id": str(sheet.project_id)}


async def _view(db: AsyncSession, user: User, w: Workflow) -> dict:
    src = w.source or {}
    found = await _sheets(db, user, [i for i in (src.get("a_sheet_id"), src.get("b_sheet_id")) if i])
    return {
        "id": str(w.id),
        "name": w.name,
        "a": _side(found.get(src.get("a_sheet_id"))),
        "b": _side(found.get(src.get("b_sheet_id"))),
        "keys": src.get("keys") or [],
        "compare": src.get("compare") or [],
        "last": src.get("last"),
        "created_at": w.created_at.isoformat() if w.created_at else None,
    }


async def _one(db: AsyncSession, user: User, rid: UUID) -> Workflow:
    w = (await db.execute(select(Workflow).where(
        Workflow.id == rid, Workflow.user_id == user.id, Workflow.kind == KIND
    ))).scalars().first()
    if w is None:
        raise HTTPException(status_code=404, detail="Reconciliation not found")
    return w


@router.get("")
async def list_reconciliations(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    flows = (await db.execute(
        select(Workflow).where(Workflow.user_id == current_user.id, Workflow.kind == KIND)
        .order_by(Workflow.created_at.desc())
    )).scalars().all()
    return [await _view(db, current_user, w) for w in flows]


@router.post("")
async def create_reconciliation(
    body: ReconciliationBody,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="Give the reconciliation a name.")
    if body.a_sheet_id == body.b_sheet_id:
        raise HTTPException(status_code=400, detail="Pick two different sheets to compare.")
    found = await _sheets(db, current_user, [body.a_sheet_id, body.b_sheet_id])
    if len(found) != 2 or not all(s.base_file_url for s in found.values()):
        raise HTTPException(status_code=400, detail="Pick two of your sheets to compare.")
    keys = [k for k in body.keys if len(k) == 2 and k[0] and k[1]]
    if not keys:
        raise HTTPException(status_code=400, detail="Choose the column that identifies a row in each sheet.")
    compare = [c for c in body.compare if len(c) == 2 and c[0] and c[1]]
    w = Workflow(
        user_id=current_user.id, name=body.name.strip()[:120], kind=KIND,
        steps=[], rules=[], targets=[], auto_land=False,
        source={"a_sheet_id": body.a_sheet_id, "b_sheet_id": body.b_sheet_id,
                "keys": keys, "compare": compare},
    )
    db.add(w)
    await db.commit()
    await db.refresh(w)
    return await _view(db, current_user, w)


@router.delete("/{rid}")
async def delete_reconciliation(
    rid: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    w = await _one(db, current_user, rid)
    await db.delete(w)
    await db.commit()
    return {"deleted": True}


def _run(a_url, a_deltas, b_url, b_deltas, b_attachments, keys, compare, limit) -> dict:
    # A is opened as `staging`, B as `base_raw`: the pair a pipeline run uses,
    # so both sit in one locked-down connection.
    con = pl.open_run_connection(a_url, a_deltas, b_url, b_deltas, b_attachments)
    try:
        return reconcile(con, keys, compare, limit=limit)
    finally:
        con.close()


@router.get("/{rid}/result")
async def run_reconciliation(
    rid: UUID,
    limit: int = 200,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Compare the two sheets as they are right now."""
    w = await _one(db, current_user, rid)
    src = dict(w.source or {})
    found = await _sheets(db, current_user, [src["a_sheet_id"], src["b_sheet_id"]])
    a, b = found.get(src["a_sheet_id"]), found.get(src["b_sheet_id"])
    if a is None or b is None or not a.base_file_url or not b.base_file_url:
        raise HTTPException(
            status_code=410,
            detail="One of the two sheets no longer exists. Delete this reconciliation and make it again.",
        )
    try:
        result = await asyncio.to_thread(
            _run, a.base_file_url, await get_deltas(db, a.id),
            b.base_file_url, await get_deltas(db, b.id),
            await get_sheet_attachments(db, b.id),
            src.get("keys") or [], src.get("compare") or [], max(1, min(int(limit), 5000)),
        )
    except ReconcileError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:                                # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"The comparison could not run: {str(e)[:300]}")

    src["last"] = {"at": datetime.utcnow().isoformat(), "counts": result["counts"]}
    w.source = src
    await db.commit()
    return {**(await _view(db, current_user, w)), "result": result}
