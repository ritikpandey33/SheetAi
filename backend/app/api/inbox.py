"""
Email intake endpoints, and the loop that polls the mailbox.

Development setup: one Gmail mailbox, read over IMAP with an app password
(`INBOX_IMAP_USER` / `INBOX_IMAP_PASSWORD` in backend/.env). Each workflow
gets `<mailbox>+<tag>@gmail.com`. Nothing needs to be reachable from the
internet, which is the point while the app runs on a laptop.
"""
import asyncio
import logging
import os
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_current_user
from app.api.workflows import _workflow_or_404
from app.db.models import InboundMessage, User, Workflow
from app.db.session import AsyncSessionLocal, get_db
from app.inbox import imap
from app.inbox.processor import handle_message, process_attachments

logger = logging.getLogger(__name__)

router = APIRouter()            # /api/inbox
workflow_router = APIRouter()   # /api/workflows/{id}/inbox

_poll_lock = asyncio.Lock()


def _message_view(m: InboundMessage) -> dict:
    return {
        "id": str(m.id),
        "from_addr": m.from_addr,
        "to_addr": m.to_addr,
        "subject": m.subject,
        "body_preview": (m.body_text or "")[:300],
        "received_at": m.received_at.isoformat() if m.received_at else None,
        "status": m.status,
        "error": m.error,
        "attachments": [
            {k: a.get(k) for k in
             ("index", "filename", "content_type", "size", "outcome", "reason",
              "run_id", "run_status")}
            for a in (m.attachments or [])
        ],
    }


async def poll_once() -> dict:
    """Fetch new workflow mail and act on it. Safe to call concurrently: a
    second caller waits rather than fetching the same messages in parallel."""
    cfg = imap.config_from_env()
    if cfg is None:
        return {"configured": False, "fetched": 0}
    async with _poll_lock:
        watches = await watch_list(cfg.mailbox)
        messages = await asyncio.to_thread(imap.fetch_workflow_mail, cfg, watches)
        done = []
        for uid, raw in messages:
            try:
                async with AsyncSessionLocal() as db:
                    await handle_message(db, raw, cfg.mailbox)
                done.append(uid)
            except Exception:                             # noqa: BLE001
                # Left unlabelled, so the next poll tries it again.
                logger.exception("inbox: could not handle message uid=%s", uid)
        await asyncio.to_thread(imap.mark_processed, cfg, done)
        return {"configured": True, "watching": len(watches),
                "fetched": len(messages), "handled": len(done)}


async def watch_list(mailbox: str) -> list[imap.Watch]:
    """What to look for: each email-enabled workflow's senders, from the moment
    email was switched on, plus its optional `+tag` address."""
    from datetime import datetime

    from app.inbox.mail import workflow_address

    watches: list[imap.Watch] = []
    async with AsyncSessionLocal() as db:
        flows = (
            await db.execute(select(Workflow).where(Workflow.kind == "pipeline"))
        ).scalars().all()
        changed = False
        for w in flows:
            src = dict(w.source or {})
            if not src.get("email_enabled"):
                continue
            if not src.get("email_enabled_at"):
                # Turned on before the switch time was recorded. Its last edit
                # is the best available "since"; recorded so it stops moving.
                src["email_enabled_at"] = (w.updated_at or datetime.utcnow()).isoformat()
                w.source = src
                changed = True
            since = datetime.fromisoformat(src["email_enabled_at"])
            for sender in src.get("allowed_senders") or []:
                watches.append(imap.Watch("sender", sender, since))
            if src.get("email_tag"):
                watches.append(imap.Watch(
                    "tag", workflow_address(mailbox, src["email_tag"]), since))
        if changed:
            await db.commit()
    return watches


async def poll_forever() -> None:
    seconds = max(15, int(os.environ.get("INBOX_POLL_SECONDS", "60") or 60))
    logger.info("inbox: polling %s every %ss", imap.config_from_env().mailbox, seconds)
    while True:
        try:
            result = await poll_once()
            if result.get("fetched"):
                logger.info("inbox: %s", result)
        except Exception:                                 # noqa: BLE001
            logger.exception("inbox: poll failed")
        await asyncio.sleep(seconds)


# ── Endpoints ────────────────────────────────────────────────────────────────

@router.get("/status")
async def inbox_status(current_user: User = Depends(get_current_user)):
    cfg = imap.config_from_env()
    return {"configured": cfg is not None, "mailbox": cfg.mailbox if cfg else None}


@router.post("/check")
async def check_now(current_user: User = Depends(get_current_user)):
    """Poll now instead of waiting for the next tick."""
    try:
        return await poll_once()
    except Exception as e:                                # noqa: BLE001
        logger.exception("inbox: manual check failed")
        raise HTTPException(status_code=502, detail=f"Could not read the mailbox: {e}")


@workflow_router.get("/{workflow_id}/inbox")
async def workflow_inbox(
    workflow_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    w = await _workflow_or_404(workflow_id, current_user, db)
    rows = (
        await db.execute(
            select(InboundMessage)
            .where(InboundMessage.workflow_id == w.id)
            .order_by(InboundMessage.created_at.desc())
            .limit(50)
        )
    ).scalars().all()
    return {"messages": [_message_view(m) for m in rows]}


async def _message_or_404(mid: UUID, user: User, db: AsyncSession) -> InboundMessage:
    m = (
        await db.execute(
            select(InboundMessage).where(
                InboundMessage.id == mid, InboundMessage.user_id == user.id
            )
        )
    ).scalars().first()
    if not m or not m.workflow_id:
        raise HTTPException(status_code=404, detail="Message not found")
    return m


@router.post("/messages/{message_id}/allow-sender")
async def allow_sender(
    message_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Add the sender to the workflow's list and process the held message."""
    m = await _message_or_404(message_id, current_user, db)
    w = await _workflow_or_404(m.workflow_id, current_user, db)
    allowed = list((w.source or {}).get("allowed_senders") or [])
    if m.from_addr and m.from_addr not in allowed:
        allowed.append(m.from_addr)
    w.source = {**(w.source or {}), "allowed_senders": allowed}
    m.status = "processed" if m.attachments else "no_attachments"
    m.error = None if m.attachments else "The email had no attachments to read."
    await db.commit()
    await process_attachments(db, m, w, current_user)
    return _message_view(m)


@router.post("/messages/{message_id}/attachments/{index}/process")
async def process_anyway(
    message_id: UUID,
    index: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Run one attachment the check skipped or was unsure about."""
    m = await _message_or_404(message_id, current_user, db)
    w = await _workflow_or_404(m.workflow_id, current_user, db)
    entry = next((a for a in (m.attachments or []) if a.get("index") == index), None)
    if entry is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    if entry.get("outcome") == "run":
        raise HTTPException(status_code=400, detail="That attachment has already been run.")
    await process_attachments(db, m, w, current_user, only=index, check_relevance=False)
    return _message_view(m)
