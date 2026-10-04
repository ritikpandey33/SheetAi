"""
Upload links: a page a supplier opens, with no account, to send a file to one
workflow - and to be told at once what is wrong with it.

"We check your file the moment you upload it, so you can fix problems right
away - no back-and-forth emails."

WHAT A LINK IS
--------------
A random token on the workflow (`source.links`), with a label for who it was
given to. Whoever holds the URL can upload to THAT workflow and nothing else.

WHAT THE PUBLIC SIDE CAN DO, AND CANNOT
---------------------------------------
This is the only part of SheetAI reachable without signing in, so it is kept
narrow on purpose:
  - It can learn the owner's display name, the link's label, the workflow's
    checks in the owner's words, and the results of earlier uploads THROUGH
    THIS LINK. Nothing else: no sheet contents, no other workflow, no rows
    that did not come from the uploader's own file.
  - It can upload a file (same types as everywhere, 25 MB). The file goes
    through the same pipeline as any other; nothing here writes to a sheet
    except by that pipeline's rules.
  - Uploads per link are capped per hour: a PDF or photo costs a paid parse
    and a model call, and an unauthenticated URL must not be a way to run up
    that bill.
  - A link can be switched off or deleted by the owner; an unknown or
    switched-off token is a plain 404.

ACCEPTED OR NOT
---------------
The file is staged and measured. If every row passes the workflow's checks it
is ACCEPTED: it becomes an ordinary run (waiting for the owner, or added
automatically, as the workflow is set). If any row is held, nothing is kept:
the uploader is shown each problem - the check, the row, the values - and can
upload a corrected file, or send this one anyway with a note, in which case
it is accepted with its held rows for the owner to decide on.
"""
from __future__ import annotations

import secrets
import time
from datetime import datetime
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File as FastAPIFile, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import pipeline as pl
from app.api.auth import get_current_user
from app.api.workflow_runs import (
    _own_sheet,
    _plan_targets,
    _run_rules,
    land_run,
    run_file,
)
from app.api.workflows import _workflow_or_404
from app.db.cleanup import purge_sheets
from app.db.models import User, Workflow, WorkflowRun
from app.db.session import get_db

# Signed-in: managing a workflow's links.
workflow_router = APIRouter()
# No sign-in: what a link holder can reach.
public_router = APIRouter()

MAX_BYTES = 25 * 1024 * 1024
UPLOADS_PER_HOUR = 30
_recent: dict[str, list[float]] = {}


def _links(w: Workflow) -> list[dict]:
    return list((w.source or {}).get("links") or [])


def _save_links(w: Workflow, links: list[dict]) -> None:
    w.source = {**(w.source or {}), "links": links}


async def _uploads(db: AsyncSession, w: Workflow) -> dict[str, list[WorkflowRun]]:
    runs = (await db.execute(
        select(WorkflowRun).where(WorkflowRun.workflow_id == w.id)
        .order_by(WorkflowRun.created_at.desc())
    )).scalars().all()
    out: dict[str, list[WorkflowRun]] = {}
    for r in runs:
        token = ((r.report or {}).get("link") or {}).get("token")
        if token:
            out.setdefault(token, []).append(r)
    return out


# ── Owner: manage links ──────────────────────────────────────────────────────

class LinkBody(BaseModel):
    label: str


class LinkPatch(BaseModel):
    active: bool


@workflow_router.get("/{workflow_id}/links")
async def list_links(
    workflow_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    w = await _workflow_or_404(workflow_id, current_user, db)
    uploads = await _uploads(db, w)
    return [
        {**link, "uploads": len(uploads.get(link["token"], [])),
         "last_upload": (uploads[link["token"]][0].created_at.isoformat()
                         if uploads.get(link["token"]) and uploads[link["token"]][0].created_at else None)}
        for link in _links(w)
    ]


@workflow_router.post("/{workflow_id}/links")
async def create_link(
    workflow_id: UUID,
    body: LinkBody,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    w = await _workflow_or_404(workflow_id, current_user, db)
    if w.kind != "pipeline":
        raise HTTPException(status_code=400, detail="Only a workflow that receives files can have an upload link.")
    label = body.label.strip()[:80]
    if not label:
        raise HTTPException(status_code=400, detail="Say who this link is for, e.g. the supplier's name.")
    link = {
        # 32 url-safe characters from the OS's random source: not guessable.
        "token": secrets.token_urlsafe(24),
        "label": label,
        "active": True,
        "created_at": datetime.utcnow().isoformat(),
    }
    _save_links(w, _links(w) + [link])
    await db.commit()
    return {**link, "uploads": 0, "last_upload": None}


@workflow_router.patch("/{workflow_id}/links/{token}")
async def set_link_active(
    workflow_id: UUID,
    token: str,
    body: LinkPatch,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    w = await _workflow_or_404(workflow_id, current_user, db)
    links = _links(w)
    if not any(l["token"] == token for l in links):
        raise HTTPException(status_code=404, detail="Link not found")
    _save_links(w, [{**l, "active": body.active} if l["token"] == token else l for l in links])
    await db.commit()
    return {"active": body.active}


@workflow_router.delete("/{workflow_id}/links/{token}")
async def delete_link(
    workflow_id: UUID,
    token: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    w = await _workflow_or_404(workflow_id, current_user, db)
    _save_links(w, [l for l in _links(w) if l["token"] != token])
    await db.commit()
    return {"deleted": True}


# ── Public: the link holder ──────────────────────────────────────────────────

async def _by_token(db: AsyncSession, token: str) -> tuple[Workflow, dict, User]:
    """The workflow, link and owner for a token - or a 404 that says nothing
    about whether the token ever existed."""
    gone = HTTPException(status_code=404, detail="This upload link is not active.")
    if not token or len(token) < 20 or len(token) > 64:
        raise gone
    w = (await db.execute(
        select(Workflow).where(
            Workflow.kind == "pipeline",
            Workflow.source.contains({"links": [{"token": token}]}),
        )
    )).scalars().first()
    link = next((l for l in _links(w) if l.get("token") == token), None) if w else None
    if w is None or link is None or not link.get("active"):
        raise gone
    owner = (await db.execute(select(User).where(User.id == w.user_id))).scalars().first()
    if owner is None:
        raise gone
    return w, link, owner


def _owner_name(u: User) -> str:
    return (u.name or "").strip() or u.email.split("@")[0]


def _result_label(r: WorkflowRun) -> str:
    rep = r.report or {}
    rows = int(rep.get("rows_in") or 0)
    held = int(rep.get("held") or 0)
    if r.status == "failed":
        return "Could not be read"
    if held:
        return f"Accepted with a note · {rows - held} of {rows} rows passed"
    return f"Accepted · all {rows} rows" if rows != 1 else "Accepted · 1 row"


@public_router.get("/{token}")
async def link_info(token: str, db: AsyncSession = Depends(get_db)):
    w, link, owner = await _by_token(db, token)
    mine = (await _uploads(db, w)).get(token, [])
    key = [c for t in (w.targets or []) for c in (t.get("dedupe_key") or [])]
    checks = [str(r.get("text") or r.get("name")) for r in (w.rules or []) if r.get("severity") != "warn"]
    return {
        "company": _owner_name(owner),
        "label": link["label"],
        "accepts": ["xlsx", "xls", "csv", "pdf", "jpg", "png"],
        "max_mb": MAX_BYTES // (1024 * 1024),
        # The owner's own words. Shown so the sender knows what will be checked.
        "checks": checks,
        "duplicate_key": key,
        "previous": [
            {"filename": r.source_filename,
             "at": r.created_at.isoformat() if r.created_at else None,
             "result": _result_label(r)}
            for r in mine[:10]
        ],
    }


def _throttle(token: str) -> None:
    now = time.time()
    recent = [t for t in _recent.get(token, []) if now - t < 3600]
    if len(recent) >= UPLOADS_PER_HOUR:
        raise HTTPException(
            status_code=429,
            detail="Too many uploads through this link in the last hour. Please try again later.",
        )
    recent.append(now)
    _recent[token] = recent


@public_router.post("/{token}")
async def link_upload(
    token: str,
    file: UploadFile = FastAPIFile(...),
    # Set when the uploader chooses to send a file that has problems anyway.
    send_anyway: bool = Form(False),
    note: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    w, link, owner = await _by_token(db, token)
    _throttle(token)
    filename = (file.filename or "upload").replace("\\", "/").split("/")[-1][:150]
    data = await file.read(MAX_BYTES + 1)
    note = note.strip()[:1000]

    # Staged and measured, but NOT added: whether it is kept is decided below.
    run = await run_file(db, owner, w, data, filename, hold=True, max_bytes=MAX_BYTES)
    staging = await _own_sheet(db, owner, run.staging_sheet_id)

    async def discard() -> None:
        if staging is not None:
            await purge_sheets(db, [staging])          # removes the run with it
        else:
            await db.delete(run)
        await db.commit()

    if run.status == "failed":
        message = run.error or "This file could not be read."
        await discard()
        return {"accepted": False, "error": message, "problems": []}

    rep = run.report or {}
    target = (rep.get("targets") or [{}])[0]
    rows_in = int(rep.get("rows_in") or 0)
    held = int(rep.get("held") or 0)
    summary = {
        "rows": rows_in,
        "good": int(target.get("landing") or 0),
        "already_received": int(target.get("duplicates") or 0),
        "held": held,
    }

    if held and not send_anyway:
        problems: list[dict] = []
        try:
            measured = await _plan_targets(db, owner, w, staging, fetch=False, run=run, detail=True)
            for row in measured[0]["detail"]["held"][:25]:
                for f in row.get("failed") or []:
                    if f["severity"] != "block":
                        continue
                    problems.append({
                        # Row 1 of the file is its header, so data row 1 is line 2.
                        "line": int(row["rowid"]) + 1,
                        "check": f["text"] or f["name"],
                        "values": {c: row["values"].get(c) for c in f["columns"]},
                    })
        except pl.PipelineError as e:
            problems = [{"line": None, "check": str(e), "values": {}}]
        await discard()
        return {"accepted": False, "error": None, "problems": problems, **summary}

    # Accepted. From here it is an ordinary run of the workflow.
    report = dict(run.report or {})
    report["link"] = {"token": token, "label": link["label"], "note": note}
    run.report = report
    await db.commit()
    if run.status == "ready" and w.auto_land:
        await land_run(db, owner, w, run, staging)
    return {"accepted": True, "error": None, "problems": [], "with_note": bool(held), **summary}
