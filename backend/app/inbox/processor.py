"""
An email arrives: record it, decide what each attachment is, run the ones
that belong.

ORDER OF DECISIONS (cheapest first, and nothing is ever dropped silently)
-----------------------------------------------------------------------
1. Record the message and store every attachment's bytes — before anything
   else, so whatever happens next can be retried.
2. Which workflows? EVERY email-enabled workflow that lists the sender, in
   whichever account it lives. One sender writes to several people at a
   company, and sends different documents at different times; who the mail is
   for is not something the address decides. Each workflow gets its OWN record
   of the message, its own copy of the attachments and its own decisions.
   (A `+tag` address, where one is used, names a single workflow instead.)
3. Allowed sender? Only asked on the `+tag` path; by-sender mail is allowed by
   definition. Otherwise `unknown_sender`: held, one click from being processed.
4. Per attachment: free filters (logos, file types, a file already run for
   this workflow), then the relevance check, then `run_file` — the same entry
   point the drop zone uses.

Every attachment ends with an outcome and a reason the user can read:
run | skipped | unsure | duplicate | ignored | failed.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import uuid
from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import InboundMessage, User, Workflow
from app.files.base_store import get_base_file_store
from app.inbox import triage
from app.inbox.mail import (
    Attachment,
    InboundMail,
    email_note,
    ignore_reason,
    parse_message,
    sender_allowed,
    tag_for,
)

logger = logging.getLogger(__name__)

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


# ── Storage ──────────────────────────────────────────────────────────────────

def _store_attachment(message_id: uuid.UUID, att: Attachment) -> str:
    key = f"inbox/{message_id}/{att.index}-{_SAFE.sub('_', att.filename)[:80]}"
    fd, tmp = tempfile.mkstemp()
    with os.fdopen(fd, "wb") as fh:
        fh.write(att.data)
    return get_base_file_store().put(tmp, key)


def _read_attachment(url: str) -> bytes:
    with open(get_base_file_store().readable_path(url), "rb") as fh:
        return fh.read()


# ── Lookups ──────────────────────────────────────────────────────────────────

async def workflow_for_tag(db: AsyncSession, tag: Optional[str]) -> Optional[Workflow]:
    if not tag:
        return None
    return (
        await db.execute(
            select(Workflow).where(
                Workflow.kind == "pipeline",
                Workflow.source["email_tag"].astext == tag,
            )
        )
    ).scalars().first()


async def workflows_for_sender(
    db: AsyncSession, sender: str, received_at: datetime
) -> list[Workflow]:
    """Email-enabled workflows whose sender list includes `sender`, and which
    were switched on before this message arrived. Oldest first, so the order
    a sender's mail is offered to them in is stable."""
    flows = (
        await db.execute(
            select(Workflow).where(Workflow.kind == "pipeline").order_by(Workflow.created_at)
        )
    ).scalars().all()
    out = []
    for w in flows:
        src = w.source or {}
        if not src.get("email_enabled"):
            continue
        since = src.get("email_enabled_at")
        # A few minutes of slack: the Date header is the sender's clock.
        if since and received_at < datetime.fromisoformat(since) - timedelta(minutes=5):
            continue
        if sender_allowed(sender, list(src.get("allowed_senders") or []), []):
            out.append(w)
    return out


async def _already_run(db: AsyncSession, workflow_id, sha256: str, exclude) -> bool:
    """Has this exact file already been run through this workflow?"""
    rows = (
        await db.execute(
            select(InboundMessage.attachments).where(
                InboundMessage.workflow_id == workflow_id,
                InboundMessage.id != exclude,
            )
        )
    ).scalars().all()
    return any(
        a.get("sha256") == sha256 and a.get("outcome") == "run"
        for atts in rows for a in (atts or [])
    )


def _always_allowed(user: User, mailbox: str) -> list[str]:
    return [a for a in (user.email, mailbox) if a]


# ── Reading an attachment's start, for the relevance check ───────────────────

# Parsed document text by content hash. An email delivered to three workflows
# carries the same PDF three times; the parser is the paid, slow step, so it
# runs once per file. Small and in-process: it only has to outlive one poll.
_parsed: dict[str, str] = {}
_PARSED_MAX = 64


async def _preview(filename: str, data: bytes) -> tuple[str, Optional[str]]:
    """(text for the relevance check, full parsed text for a document or None).

    A document is parsed once here and the text handed on to the run, so a
    PDF that passes the check is not sent to the parser twice.
    """
    from app.api.workflow_runs import _DOCUMENTS, file_ext

    ext = file_ext(filename)
    if ext in _DOCUMENTS:
        import hashlib
        from app.files.parsers import parse_file_bytes_to_markdown
        key = hashlib.sha256(data).hexdigest()
        text = _parsed.get(key)
        if text is None:
            text = await parse_file_bytes_to_markdown(data, filename)
            if len(_parsed) >= _PARSED_MAX:
                _parsed.pop(next(iter(_parsed)))
            _parsed[key] = text
        return text, text
    if ext == "csv":
        return data[:4_000].decode("utf-8", errors="replace"), None
    if ext in ("xlsx", "xls"):
        def read():
            from app.files.ingest import xlsx_sheets
            fd, tmp = tempfile.mkstemp(suffix=f".{ext}")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                tabs = xlsx_sheets(tmp)
            finally:
                os.remove(tmp)
            if not tabs:
                return ""
            _name, headers, rows = tabs[0]
            return "\n".join(", ".join(r) for r in [headers, *rows[:15]])
        return await asyncio.to_thread(read), None
    return "", None


async def _target_columns(db: AsyncSession, user: User, workflow: Workflow) -> list[str]:
    from app.api.workflow_runs import _current_columns, _own_sheet
    from app.db.delta_log import get_deltas

    targets = workflow.targets or []
    sheet = await _own_sheet(db, user, targets[0]["sheet_id"]) if targets else None
    if sheet is None or not sheet.base_file_url:
        return []
    from app.files.attachments import get_sheet_attachments
    return await asyncio.to_thread(
        _current_columns, sheet.base_file_url, await get_deltas(db, sheet.id),
        await get_sheet_attachments(db, sheet.id),
    )


# ── Processing attachments ───────────────────────────────────────────────────

async def process_attachments(
    db: AsyncSession,
    record: InboundMessage,
    workflow: Workflow,
    user: User,
    *,
    only: Optional[int] = None,
    check_relevance: bool = True,
) -> None:
    """Decide and run each pending attachment. Commits as it goes, so a crash
    halfway leaves the finished attachments recorded.

    `only` processes one attachment (the user pressed "process anyway"), with
    the relevance check skipped — the user has already decided.

    Each workflow decides on its own copy of the message. The same file reaching
    two workflows is not a duplicate: "already sent" is asked per workflow.
    """
    from app.api.workflow_runs import accepts, run_file
    from app.ai.llm_json import call_json

    note = email_note(InboundMail(
        message_id=record.message_id, from_addr=record.from_addr or "",
        to_addrs=[], subject=record.subject or "", body_text=record.body_text or "",
        received_at=record.received_at or datetime.utcnow(),
    ))

    for entry in list(record.attachments or []):
        i = entry["index"]
        if only is not None and i != only:
            continue
        if only is None and entry.get("outcome") not in (None, "pending"):
            continue

        def save(**changes):
            record.attachments = [
                {**a, **changes} if a["index"] == i else a for a in record.attachments
            ]

        att = Attachment(index=i, filename=entry["filename"],
                         content_type=entry.get("content_type", ""),
                         data=b"", inline=bool(entry.get("inline")))
        if only is None:
            # Size decides "logo or document" for images; the stored size stands
            # in for the bytes, which have not been read back yet.
            att.data = b"\0" * int(entry.get("size") or 0)
            why = ignore_reason(att, accepts(att.filename))
            if why:
                save(outcome="ignored", reason=why)
                await db.commit()
                continue
            if await _already_run(db, workflow.id, entry["sha256"], record.id):
                save(outcome="duplicate",
                     reason="the same file was already sent to this workflow")
                await db.commit()
                continue

        try:
            data = await asyncio.to_thread(_read_attachment, entry["url"])
            preview, text = await _preview(entry["filename"], data)
            if check_relevance and only is None:
                columns = await _target_columns(db, user, workflow)
                decision, reason = await triage.decide(
                    call_json,
                    workflow_name=workflow.name, columns=columns,
                    instructions=(workflow.source or {}).get("instructions") or "",
                    email_note=note, filename=entry["filename"], preview=preview,
                )
                if decision != "yes":
                    save(outcome="skipped" if decision == "no" else "unsure", reason=reason)
                    await db.commit()
                    continue
            run = await run_file(
                db, user, workflow, data, entry["filename"],
                text=text, email_note=note, inbound_message_id=record.id,
            )
            save(outcome="run", run_id=str(run.id), run_status=run.status,
                 reason=run.error or "", workflow_id=str(workflow.id),
                 workflow_name=workflow.name)
        except HTTPException as e:
            save(outcome="failed", reason=str(e.detail))
        except Exception as e:                            # noqa: BLE001
            logger.exception("inbox attachment failed")
            save(outcome="failed", reason=str(e)[:300])
        await db.commit()


# ── One message ──────────────────────────────────────────────────────────────

async def handle_message(
    db: AsyncSession, raw: bytes, mailbox: str
) -> list[InboundMessage]:
    """Record an email for every workflow it is for, and act on each copy.

    Idempotent per (Message-ID, workflow). Returns [] for mail that is not for
    any workflow — the user's own everyday mail — which is not recorded at all.
    """
    mail = parse_message(raw)

    tag = tag_for(mailbox, mail.to_addrs)
    if tag:
        workflow = await workflow_for_tag(db, tag)
        enabled = workflow is not None and bool((workflow.source or {}).get("email_enabled"))
        targets: list[tuple[Optional[Workflow], bool]] = [(workflow if enabled else None, False)]
        owner = workflow.user_id if workflow else None
    else:
        # The ordinary case: a supplier wrote to the address they already know.
        # Every workflow that lists them receives it.
        matches = await workflows_for_sender(db, mail.from_addr, mail.received_at)
        if not matches:
            return []
        targets = [(w, True) for w in matches]
        owner = None

    records: list[InboundMessage] = []
    failed: Optional[Exception] = None
    for workflow, by_sender in targets:
        # One workflow failing must not stop the others receiving the mail.
        try:
            records.append(
                await _deliver(db, mail, mailbox, workflow, by_sender, tag, owner)
            )
        except Exception as e:                            # noqa: BLE001
            await db.rollback()
            logger.exception(
                "inbox: delivery to workflow %s failed", getattr(workflow, "id", None)
            )
            failed = e
    if failed is not None:
        # Raised AFTER the others were served: the caller leaves the mail
        # unlabelled, the next poll offers it again, and the workflows that
        # already have it skip it (idempotent per workflow).
        raise failed
    return records


async def _deliver(
    db: AsyncSession, mail: InboundMail, mailbox: str,
    workflow: Optional[Workflow], by_sender: bool, tag: Optional[str], owner,
) -> InboundMessage:
    """One workflow's copy of the message: record it, then process it."""
    workflow_id = workflow.id if workflow is not None else None
    same = select(InboundMessage).where(InboundMessage.message_id == mail.message_id)
    same = same.where(
        InboundMessage.workflow_id == workflow_id if workflow_id is not None
        else InboundMessage.workflow_id.is_(None)
    )
    existing = (await db.execute(same)).scalars().first()
    if existing is not None:
        return existing

    record = InboundMessage(
        id=uuid.uuid4(),
        user_id=workflow.user_id if workflow else owner,
        workflow_id=workflow_id,
        message_id=mail.message_id,
        from_addr=mail.from_addr,
        to_addr=next((a for a in mail.to_addrs if "+" in a), ", ".join(mail.to_addrs))[:300],
        subject=mail.subject[:500],
        body_text=mail.body_text,
        received_at=mail.received_at,
        status="received",
        attachments=[],
    )
    # Stored per record, not shared: deleting one workflow removes its messages
    # and their files, and must not take another workflow's copy with it.
    stored = []
    for att in mail.attachments:
        url = await asyncio.to_thread(_store_attachment, record.id, att)
        stored.append({
            "index": att.index, "filename": att.filename, "content_type": att.content_type,
            "size": att.size, "sha256": att.sha256, "inline": att.inline, "url": url,
            "outcome": "pending", "reason": "",
        })
    record.attachments = stored
    db.add(record)

    if workflow is None:
        record.status = "no_workflow"
        record.error = (
            f"Nothing is set up to receive mail at +{tag}." if tag
            else "This message was not sent to a workflow address."
        )
        await db.commit()
        return record

    user = (await db.execute(select(User).where(User.id == workflow.user_id))).scalars().first()
    allowed = list((workflow.source or {}).get("allowed_senders") or [])
    if not by_sender and not sender_allowed(
        mail.from_addr, allowed, _always_allowed(user, mailbox)
    ):
        record.status = "unknown_sender"
        record.error = f"{mail.from_addr} is not on this workflow's list of senders."
        await db.commit()
        return record

    if not stored:
        record.status = "no_attachments"
        record.error = "The email had no attachments to read."
        await db.commit()
        return record

    record.status = "processed"
    await db.commit()
    await process_attachments(db, record, workflow, user)
    return record
