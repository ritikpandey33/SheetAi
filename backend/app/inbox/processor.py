"""
An email arrives: record it, decide what each attachment is, run the ones
that belong.

ORDER OF DECISIONS (cheapest first, and nothing is ever dropped silently)
-----------------------------------------------------------------------
1. Record the message and store every attachment's bytes — before anything
   else, so whatever happens next can be retried.
2. Which workflow? From the `+tag` it was sent to. None -> `no_workflow`.
3. Allowed sender? Otherwise `unknown_sender`: held with its attachments,
   one click away from being processed once the sender is allowed.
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

async def _preview(filename: str, data: bytes) -> tuple[str, Optional[str]]:
    """(text for the relevance check, full parsed text for a document or None).

    A document is parsed once here and the text handed on to the run, so a
    PDF that passes the check is not sent to the parser twice.
    """
    from app.api.workflow_runs import _DOCUMENTS, file_ext

    ext = file_ext(filename)
    if ext in _DOCUMENTS:
        from app.files.parsers import parse_file_bytes_to_markdown
        text = await parse_file_bytes_to_markdown(data, filename)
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
    alternatives: Optional[list[Workflow]] = None,
) -> None:
    """Decide and run each pending attachment. Commits as it goes, so a crash
    halfway leaves the finished attachments recorded.

    `only` processes one attachment (the user pressed "process anyway"), with
    the relevance check skipped — the user has already decided.

    `alternatives`: other workflows the same sender feeds. Each attachment is
    offered to `workflow` first and then to them, and runs in the first one
    whose relevance check says yes — one supplier sending both invoices and
    delivery notes, to two workflows, from one address.
    """
    from app.api.workflow_runs import accepts, run_file
    from app.ai.llm_json import call_json

    note = email_note(InboundMail(
        message_id=record.message_id, from_addr=record.from_addr or "",
        to_addrs=[], subject=record.subject or "", body_text=record.body_text or "",
        received_at=record.received_at or datetime.utcnow(),
    ))
    columns_by: dict = {}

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
            chosen = workflow
            if check_relevance and only is None:
                decision, reason = "no", ""
                for candidate in [workflow, *(alternatives or [])]:
                    if candidate.id not in columns_by:
                        columns_by[candidate.id] = await _target_columns(db, user, candidate)
                    d, r = await triage.decide(
                        call_json,
                        workflow_name=candidate.name, columns=columns_by[candidate.id],
                        instructions=(candidate.source or {}).get("instructions") or "",
                        email_note=note, filename=entry["filename"], preview=preview,
                    )
                    if d == "yes":
                        decision, reason, chosen = d, r, candidate
                        break
                    if d == "unsure" and decision == "no":
                        decision, reason = d, r
                    elif decision == "no" and not reason:
                        reason = r
                if decision != "yes":
                    save(outcome="skipped" if decision == "no" else "unsure", reason=reason)
                    await db.commit()
                    continue
            run = await run_file(
                db, user, chosen, data, entry["filename"],
                text=text, email_note=note, inbound_message_id=record.id,
            )
            save(outcome="run", run_id=str(run.id), run_status=run.status,
                 reason=run.error or "", workflow_id=str(chosen.id),
                 workflow_name=chosen.name)
        except HTTPException as e:
            save(outcome="failed", reason=str(e.detail))
        except Exception as e:                            # noqa: BLE001
            logger.exception("inbox attachment failed")
            save(outcome="failed", reason=str(e)[:300])
        await db.commit()


# ── One message ──────────────────────────────────────────────────────────────

async def handle_message(
    db: AsyncSession, raw: bytes, mailbox: str
) -> Optional[InboundMessage]:
    """Record an email and act on it. Idempotent on Message-ID.

    Returns None for mail that is not for any workflow — the user's own
    everyday mail — which is not recorded at all.
    """
    mail = parse_message(raw)
    existing = (
        await db.execute(
            select(InboundMessage).where(InboundMessage.message_id == mail.message_id)
        )
    ).scalars().first()
    if existing is not None:
        return existing

    tag = tag_for(mailbox, mail.to_addrs)
    alternatives: list[Workflow] = []
    if tag:
        workflow = await workflow_for_tag(db, tag)
        by_sender = False
    else:
        # The ordinary case: a supplier wrote to the address they already know.
        # Which workflow is decided by who they are.
        matches = await workflows_for_sender(db, mail.from_addr, mail.received_at)
        if not matches:
            return None
        workflow, alternatives = matches[0], matches[1:]
        by_sender = True
    enabled = workflow is not None and bool((workflow.source or {}).get("email_enabled"))

    record = InboundMessage(
        id=uuid.uuid4(),
        user_id=workflow.user_id if workflow else None,
        workflow_id=workflow.id if enabled else None,
        message_id=mail.message_id,
        from_addr=mail.from_addr,
        to_addr=next((a for a in mail.to_addrs if "+" in a), ", ".join(mail.to_addrs))[:300],
        subject=mail.subject[:500],
        body_text=mail.body_text,
        received_at=mail.received_at,
        status="received",
        attachments=[],
    )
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

    if not enabled:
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
    await process_attachments(db, record, workflow, user, alternatives=alternatives)
    return record
