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
4. Per attachment: free filters (logos, file types, a file this workflow has
   already had), then ONE routing decision for all of an account's subscribed
   workflows (`router.py`), then `run_file` in the workflows it chose - the
   same entry point the drop zone uses. A workflow reached through its `+tag`
   address, or a file the user sends by hand, is checked on its own
   (`triage.py`).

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
from app.inbox import router, triage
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

async def _own_check(
    db: AsyncSession, user: User, workflow: Workflow, call,
    *, note: str, filename: str, document: str,
) -> tuple[str, str]:
    """The workflow looks for itself, after the router could not tell.

    It has more to go on than the router did: far more of the document, real
    rows from its own sheet, and its rules. Decided by the user 2026-10-04: if
    the workflow recognises the document, it carries on exactly as it would
    for any other file (including adding rows on its own, if it is set to).
    """
    from app.api.workflow_runs import _own_sheet
    from app.db.delta_log import get_deltas
    from app.files.attachments import get_sheet_attachments
    from app.files.base_reader import read_window

    columns = await _target_columns(db, user, workflow)
    sample: list[list] = []
    targets = workflow.targets or []
    sheet = await _own_sheet(db, user, targets[0]["sheet_id"]) if targets else None
    if sheet is not None and sheet.base_file_url:
        try:
            window = await asyncio.to_thread(
                read_window, sheet.base_file_url, await get_deltas(db, sheet.id), 0, 3,
                await get_sheet_attachments(db, sheet.id),
            )
            sample = window.get("rows") or []
        except Exception:                                 # noqa: BLE001
            sample = []   # an empty or unreadable sheet just means no examples
    rules = [str(r.get("text") or r.get("name") or "") for r in (workflow.rules or [])]
    return await triage.decide(
        call,
        workflow_name=workflow.name, columns=columns,
        instructions=(workflow.source or {}).get("instructions") or "",
        email_note=note, filename=filename, preview=document,
        sample_rows=sample, rules=[r for r in rules if r],
        preview_chars=triage.DEEP_PREVIEW_CHARS,
    )


# ── Routing one account's workflows together ─────────────────────────────────

async def _candidate(db: AsyncSession, user: User, workflow: Workflow, call) -> dict:
    """The workflow as the router sees it: its card, written once and kept
    until the name, the target's columns or the document notes change."""
    columns = await _target_columns(db, user, workflow)
    source = dict(workflow.source or {})
    instructions = source.get("instructions") or ""
    digest = router.card_hash(workflow.name, columns, instructions)
    card = router.stored_card(source, digest)
    if card is None:
        card = await router.write_card(call, workflow.name, columns, instructions)
        source["card"] = {"text": card, "hash": digest}
        workflow.source = source
        await db.commit()
    return {"id": str(workflow.id), "name": workflow.name, "card": card, "columns": columns}


async def route_attachments(
    db: AsyncSession, pairs: list[tuple[InboundMessage, Workflow]], user: User
) -> None:
    """Decide each attachment ONCE for all of one account's subscribed
    workflows, then run it in the ones chosen.

    `pairs`: each workflow with its own record of the message. Every record
    ends with an outcome per attachment - the workflows that did not get a
    document say who did, so nothing looks lost. Commits as it goes.
    """
    from app.api.workflow_runs import accepts, run_file
    from app.ai.llm_json import call_json

    first = pairs[0][0]
    note = email_note(InboundMail(
        message_id=first.message_id, from_addr=first.from_addr or "",
        to_addrs=[], subject=first.subject or "", body_text=first.body_text or "",
        received_at=first.received_at or datetime.utcnow(),
    ))

    def save(record: InboundMessage, i: int, **changes) -> None:
        record.attachments = [
            {**a, **changes} if a["index"] == i else a for a in record.attachments
        ]

    for i in [a["index"] for a in first.attachments or []]:
        # Free filters first, per workflow: they cost nothing.
        live: list[tuple[InboundMessage, Workflow, dict]] = []
        for record, workflow in pairs:
            entry = next((a for a in record.attachments or [] if a["index"] == i), None)
            if entry is None or entry.get("outcome") not in (None, "pending"):
                continue
            att = Attachment(index=i, filename=entry["filename"],
                             content_type=entry.get("content_type", ""),
                             data=b"\0" * int(entry.get("size") or 0),
                             inline=bool(entry.get("inline")))
            why = ignore_reason(att, accepts(att.filename))
            if why:
                save(record, i, outcome="ignored", reason=why)
            elif await _already_run(db, workflow.id, entry["sha256"], record.id):
                save(record, i, outcome="duplicate",
                     reason="the same file was already sent to this workflow")
            else:
                live.append((record, workflow, entry))
        await db.commit()
        if not live:
            continue

        filename = live[0][2]["filename"]
        try:
            data = await asyncio.to_thread(_read_attachment, live[0][2]["url"])
            preview, text = await _preview(filename, data)
            candidates = [await _candidate(db, user, w, call_json) for _r, w, _e in live]
            shortlisted = router.shortlist(preview, candidates)
            kind, answers = await router.route(
                call_json, email_note=note, filename=filename,
                preview=preview, candidates=shortlisted,
            )
        except Exception as e:                            # noqa: BLE001
            logger.exception("inbox: routing failed")
            for record, _w, _e in live:
                save(record, i, outcome="failed", reason=str(e)[:300])
            await db.commit()
            continue

        # Decide for every workflow FIRST (the router's answer, or the
        # workflow's own check where the router could not tell), then act - so
        # a skipped file can name every workflow that took it.
        verdicts: list[tuple[InboundMessage, Workflow, str, str, str]] = []
        for record, workflow, _entry in live:
            # Not shortlisted = too far from what this workflow takes to be
            # worth a place in the routing call.
            decision, reason = answers.get(str(workflow.id), ("no", ""))
            checked_by = "router"
            if decision == "unsure":
                checked_by = "workflow"
                try:
                    decision, reason = await _own_check(
                        db, user, workflow, call_json,
                        note=note, filename=filename, document=text or preview,
                    )
                except Exception as e:                    # noqa: BLE001
                    logger.exception("inbox: workflow's own check failed")
                    decision, reason = "unsure", f"could not check this attachment ({str(e)[:120]})"
            verdicts.append((record, workflow, decision, reason, checked_by))

        taken_by = [w.name for _r, w, d, _why, _by in verdicts if d == "yes"]
        for record, workflow, decision, reason, checked_by in verdicts:
            others = [n for n in taken_by if n != workflow.name]
            if decision == "yes":
                try:
                    run = await run_file(
                        db, user, workflow, data, filename,
                        text=text, email_note=note, inbound_message_id=record.id,
                    )
                    save(record, i, outcome="run", run_id=str(run.id),
                         run_status=run.status, reason=run.error or "", kind=kind,
                         checked_by=checked_by,
                         workflow_id=str(workflow.id), workflow_name=workflow.name)
                except HTTPException as e:
                    save(record, i, outcome="failed", reason=str(e.detail), kind=kind)
                except Exception as e:                    # noqa: BLE001
                    logger.exception("inbox attachment failed")
                    save(record, i, outcome="failed", reason=str(e)[:300], kind=kind)
            elif decision == "no":
                save(record, i, outcome="skipped", kind=kind, checked_by=checked_by,
                     reason=router.elsewhere_reason(kind, reason, others))
            else:
                # Neither the router nor the workflow could tell: the user's call.
                save(record, i, outcome="unsure", kind=kind, checked_by=checked_by, reason=reason)
            await db.commit()


# ── One message ──────────────────────────────────────────────────────────────

async def _own_check(
    db: AsyncSession, user: User, workflow: Workflow, call,
    *, note: str, filename: str, document: str,
) -> tuple[str, str]:
    """The workflow looks for itself, after the router could not tell.

    It has more to go on than the router did: far more of the document, real
    rows from its own sheet, and its rules. Decided by the user 2026-10-04: if
    the workflow recognises the document, it carries on exactly as it would
    for any other file (including adding rows on its own, if it is set to).
    """
    from app.api.workflow_runs import _own_sheet
    from app.db.delta_log import get_deltas
    from app.files.attachments import get_sheet_attachments
    from app.files.base_reader import read_window

    columns = await _target_columns(db, user, workflow)
    sample: list[list] = []
    targets = workflow.targets or []
    sheet = await _own_sheet(db, user, targets[0]["sheet_id"]) if targets else None
    if sheet is not None and sheet.base_file_url:
        try:
            window = await asyncio.to_thread(
                read_window, sheet.base_file_url, await get_deltas(db, sheet.id), 0, 3,
                await get_sheet_attachments(db, sheet.id),
            )
            sample = window.get("rows") or []
        except Exception:                                 # noqa: BLE001
            sample = []   # an empty or unreadable sheet just means no examples
    rules = [str(r.get("text") or r.get("name") or "") for r in (workflow.rules or [])]
    return await triage.decide(
        call,
        workflow_name=workflow.name, columns=columns,
        instructions=(workflow.source or {}).get("instructions") or "",
        email_note=note, filename=filename, preview=document,
        sample_rows=sample, rules=[r for r in rules if r],
        preview_chars=triage.DEEP_PREVIEW_CHARS,
    )


# ── Routing one account's workflows together ─────────────────────────────────

async def _candidate(db: AsyncSession, user: User, workflow: Workflow, call) -> dict:
    """The workflow as the router sees it: its card, written once and kept
    until the name, the target's columns or the document notes change."""
    columns = await _target_columns(db, user, workflow)
    source = dict(workflow.source or {})
    instructions = source.get("instructions") or ""
    digest = router.card_hash(workflow.name, columns, instructions)
    card = router.stored_card(source, digest)
    if card is None:
        card = await router.write_card(call, workflow.name, columns, instructions)
        source["card"] = {"text": card, "hash": digest}
        workflow.source = source
        await db.commit()
    return {"id": str(workflow.id), "name": workflow.name, "card": card, "columns": columns}


async def route_attachments(
    db: AsyncSession, pairs: list[tuple[InboundMessage, Workflow]], user: User
) -> None:
    """Decide each attachment ONCE for all of one account's subscribed
    workflows, then run it in the ones chosen.

    `pairs`: each workflow with its own record of the message. Every record
    ends with an outcome per attachment - the workflows that did not get a
    document say who did, so nothing looks lost. Commits as it goes.
    """
    from app.api.workflow_runs import accepts, run_file
    from app.ai.llm_json import call_json

    first = pairs[0][0]
    note = email_note(InboundMail(
        message_id=first.message_id, from_addr=first.from_addr or "",
        to_addrs=[], subject=first.subject or "", body_text=first.body_text or "",
        received_at=first.received_at or datetime.utcnow(),
    ))

    def save(record: InboundMessage, i: int, **changes) -> None:
        record.attachments = [
            {**a, **changes} if a["index"] == i else a for a in record.attachments
        ]

    for i in [a["index"] for a in first.attachments or []]:
        # Free filters first, per workflow: they cost nothing.
        live: list[tuple[InboundMessage, Workflow, dict]] = []
        for record, workflow in pairs:
            entry = next((a for a in record.attachments or [] if a["index"] == i), None)
            if entry is None or entry.get("outcome") not in (None, "pending"):
                continue
            att = Attachment(index=i, filename=entry["filename"],
                             content_type=entry.get("content_type", ""),
                             data=b"\0" * int(entry.get("size") or 0),
                             inline=bool(entry.get("inline")))
            why = ignore_reason(att, accepts(att.filename))
            if why:
                save(record, i, outcome="ignored", reason=why)
            elif await _already_run(db, workflow.id, entry["sha256"], record.id):
                save(record, i, outcome="duplicate",
                     reason="the same file was already sent to this workflow")
            else:
                live.append((record, workflow, entry))
        await db.commit()
        if not live:
            continue

        filename = live[0][2]["filename"]
        try:
            data = await asyncio.to_thread(_read_attachment, live[0][2]["url"])
            preview, text = await _preview(filename, data)
            candidates = [await _candidate(db, user, w, call_json) for _r, w, _e in live]
            shortlisted = router.shortlist(preview, candidates)
            kind, answers = await router.route(
                call_json, email_note=note, filename=filename,
                preview=preview, candidates=shortlisted,
            )
        except Exception as e:                            # noqa: BLE001
            logger.exception("inbox: routing failed")
            for record, _w, _e in live:
                save(record, i, outcome="failed", reason=str(e)[:300])
            await db.commit()
            continue

        taken_by = [w.name for _r, w, _e in live
                    if answers.get(str(w.id), ("no", ""))[0] == "yes"]
        for record, workflow, _entry in live:
            decision, reason = answers.get(
                str(workflow.id),
                # Not shortlisted: too far from what this workflow takes to be
                # worth a place in the routing call.
                ("no", ""),
            )
            others = [n for n in taken_by if n != workflow.name]
            checked_by = "router"
            if decision == "unsure":
                # The router could not tell. The workflow checks for itself,
                # with more of the document, its own rows and its rules - and
                # if it recognises the document, it gets on with it.
                checked_by = "workflow"
                try:
                    decision, reason = await _own_check(
                        db, user, workflow, call_json,
                        note=note, filename=filename, document=text or preview,
                    )
                except Exception as e:                    # noqa: BLE001
                    logger.exception("inbox: workflow's own check failed")
                    decision, reason = "unsure", f"could not check this attachment ({str(e)[:120]})"
            if decision == "yes":
                try:
                    run = await run_file(
                        db, user, workflow, data, filename,
                        text=text, email_note=note, inbound_message_id=record.id,
                    )
                    save(record, i, outcome="run", run_id=str(run.id),
                         run_status=run.status, reason=run.error or "", kind=kind,
                         checked_by=checked_by,
                         workflow_id=str(workflow.id), workflow_name=workflow.name)
                except HTTPException as e:
                    save(record, i, outcome="failed", reason=str(e.detail), kind=kind)
                except Exception as e:                    # noqa: BLE001
                    logger.exception("inbox attachment failed")
                    save(record, i, outcome="failed", reason=str(e)[:300], kind=kind)
            elif decision == "no":
                save(record, i, outcome="skipped", kind=kind, checked_by=checked_by,
                     reason=router.elsewhere_reason(kind, reason, others))
            else:
                # Neither the router nor the workflow could tell: the user's call.
                save(record, i, outcome="unsure", kind=kind, checked_by=checked_by, reason=reason)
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
        # Sent to one workflow's own address: no routing, that workflow decides.
        workflow = await workflow_for_tag(db, tag)
        enabled = workflow is not None and bool((workflow.source or {}).get("email_enabled"))
        record, ready = await _record(
            db, mail, mailbox, workflow if enabled else None, False, tag,
            workflow.user_id if workflow else None,
        )
        if ready:
            user = await _user(db, workflow.user_id)
            await process_attachments(db, record, workflow, user)
        return [record]

    # The ordinary case: a supplier wrote to the address they already know.
    # Every workflow that lists them receives it; within one account, ONE
    # routing decision says which of them reads each attachment.
    matches = await workflows_for_sender(db, mail.from_addr, mail.received_at)
    if not matches:
        return []
    by_account: dict = {}
    for w in matches:
        by_account.setdefault(w.user_id, []).append(w)

    records: list[InboundMessage] = []
    failed: Optional[Exception] = None
    for user_id, flows in by_account.items():
        # One account failing must not stop the others receiving the mail.
        try:
            pairs = []
            for w in flows:
                record, ready = await _record(db, mail, mailbox, w, True, None, None)
                records.append(record)
                if ready:
                    pairs.append((record, w))
            if pairs:
                await route_attachments(db, pairs, await _user(db, user_id))
        except Exception as e:                            # noqa: BLE001
            await db.rollback()
            logger.exception("inbox: delivery to account %s failed", user_id)
            failed = e
    if failed is not None:
        # Raised AFTER the others were served: the caller leaves the mail
        # unlabelled, the next poll offers it again, and whatever is already
        # decided is skipped (idempotent per workflow and per attachment).
        raise failed
    return records


async def _user(db: AsyncSession, user_id) -> User:
    return (await db.execute(select(User).where(User.id == user_id))).scalars().first()


async def _record(
    db: AsyncSession, mail: InboundMail, mailbox: str,
    workflow: Optional[Workflow], by_sender: bool, tag: Optional[str], owner,
) -> tuple[InboundMessage, bool]:
    """One workflow's own record of the message. Returns (record, ready):
    `ready` when it has attachments still waiting for a decision."""
    workflow_id = workflow.id if workflow is not None else None
    same = select(InboundMessage).where(InboundMessage.message_id == mail.message_id)
    same = same.where(
        InboundMessage.workflow_id == workflow_id if workflow_id is not None
        else InboundMessage.workflow_id.is_(None)
    )
    existing = (await db.execute(same)).scalars().first()
    if existing is not None:
        # A poll that died halfway leaves attachments undecided; pick them up.
        waiting = existing.status == "processed" and any(
            a.get("outcome") in (None, "pending") for a in existing.attachments or []
        )
        return existing, waiting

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
        return record, False

    if not by_sender:
        user = await _user(db, workflow.user_id)
        allowed = list((workflow.source or {}).get("allowed_senders") or [])
        if not sender_allowed(mail.from_addr, allowed, _always_allowed(user, mailbox)):
            record.status = "unknown_sender"
            record.error = f"{mail.from_addr} is not on this workflow's list of senders."
            await db.commit()
            return record, False

    if not stored:
        record.status = "no_attachments"
        record.error = "The email had no attachments to read."
        await db.commit()
        return record, False

    record.status = "processed"
    await db.commit()
    return record, True
