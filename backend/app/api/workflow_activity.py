"""
The activity log: everything the workflows did, with exact numbers.

There is no events table. Every line here is read back from what already
records the fact - a run, the notes on it (`report.log`, see
`workflow_runs._log`), and the emails kept per workflow - so the log cannot
disagree with the pages it links to.

What an older run can say is limited to what was kept at the time: before
2026-10-04 a run recorded its result but not when a row was fixed, left out or
added, so those show as one "added" line at the time the run finished.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_current_user
from app.db.models import InboundMessage, Sheet, User, Workflow, WorkflowRun
from app.db.session import get_db

router = APIRouter()


def _n(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _run_events(run: WorkflowRun, wf_name: str, sheets: dict) -> list[dict]:
    rep = run.report or {}
    target = (rep.get("targets") or [{}])[0]
    name = run.source_filename or "a file"
    base = {"workflow_id": str(run.workflow_id), "workflow_name": wf_name, "run_id": str(run.id)}
    events: list[dict] = []

    # 1. It arrived and was read.
    failing = [r for r in rep.get("rules") or [] if r.get("failing") and r.get("severity") != "warn"]
    link = (rep.get("link") or {}).get("label")
    how = ("by email" if run.inbound_message_id
           else f"uploaded through the link for {link}" if link else "dropped in")
    if run.status == "failed" and not (run.landed or []):
        events.append({**base, "at": _iso(run.created_at), "kind": "failed",
                       "text": f"Couldn't use {name} ({how}): {run.error or 'unknown problem'}. 0 rows added.",
                       "chip": "Couldn't read", "tone": "red", "action": "review"})
    else:
        held = int(rep.get("held") or 0)
        parts = [f"Read {name} ({how}): {_n(int(rep.get('rows_in') or 0), 'row')} found"]
        logged = any(e.get("action") == "added" for e in rep.get("log") or [])
        ready = int(target.get("landing") or 0)
        if ready and not logged and run.status == "ready":
            parts.append(f"{ready:,} ready to add")
        if int(target.get("duplicates") or 0):
            parts.append(f"{_n(int(target['duplicates']), 'duplicate')} skipped")
        if held:
            parts.append(f"{held:,} held (" + ", ".join(r["name"] for r in failing) + ")")
        waiting = run.status in ("ready", "needs_review")
        events.append({**base, "at": _iso(run.created_at), "kind": "received",
                       "text": ", ".join(parts) + ".",
                       "chip": "Waiting for you" if waiting else
                               "Nothing to add" if run.status == "closed" else None,
                       "tone": "amber" if waiting else "grey",
                       "action": "review" if waiting else "open"})

    # 2. What was done to it afterwards, from the notes on the run.
    log = rep.get("log") or []
    for e in log:
        action, rows = e.get("action"), int(e.get("rows") or 0)
        sheet_names = ", ".join(s for s in (e.get("sheets") or []) if s) or "the sheet"
        if action == "added":
            extra = []
            if e.get("duplicates"):
                extra.append(f"skipped {_n(int(e['duplicates']), 'duplicate')}")
            if e.get("held"):
                extra.append(f"{int(e['held']):,} still held")
            events.append({**base, "at": e.get("at"), "kind": "added",
                           "text": f"Added {_n(rows, 'row')} to {sheet_names} from {name}"
                                   + (". " + ", ".join(extra).capitalize() if extra else "") + ".",
                           "chip": f"Added {rows:,}", "tone": "green", "action": "sheet"})
        elif action == "undone":
            events.append({**base, "at": e.get("at"), "kind": "undone",
                           "text": f"Undid the last addition from {name}: {_n(rows, 'row')} removed from {sheet_names}.",
                           "chip": "Undone", "tone": "purple", "action": "open"})
        elif action == "fixed":
            events.append({**base, "at": e.get("at"), "kind": "decision",
                           "text": f"Fixed {e.get('column')} to {e.get('value')!r} on a held row of {name}.",
                           "chip": "By you", "tone": "purple", "action": "open"})
        elif action in ("added_anyway", "left_out", "put_back"):
            what = {"added_anyway": "marked to add anyway", "left_out": "left out",
                    "put_back": "put back for a decision"}[action]
            events.append({**base, "at": e.get("at"), "kind": "decision",
                           "text": f"{_n(rows, 'held row')} of {name} {what}.",
                           "chip": "By you", "tone": "purple", "action": "open"})

    # 3. Runs from before notes were kept: one line for the result.
    if not any(e.get("action") == "added" for e in log) and (run.landed or []):
        rows = sum(int(e.get("rows") or 0) for e in run.landed)
        names = ", ".join(sorted({e.get("sheet_name") or "the sheet" for e in run.landed}))
        events.append({**base, "at": (run.landed[-1].get("at") or _iso(run.finished_at) or _iso(run.created_at)),
                       "kind": "added", "text": f"Added {_n(rows, 'row')} to {names} from {name}.",
                       "chip": f"Added {rows:,}", "tone": "green", "action": "sheet"})
    if run.status == "undone" and not any(e.get("action") == "undone" for e in log):
        events.append({**base, "at": _iso(run.finished_at), "kind": "undone",
                       "text": f"Undid the rows added from {name}.",
                       "chip": "Undone", "tone": "purple", "action": "open"})

    # Where "Open sheet" goes.
    first = (run.landed or [{}])[-1].get("sheet_id") or target.get("sheet_id")
    for ev in events:
        if ev["action"] == "sheet" and first in sheets:
            ev["sheet"] = {"sheet_id": first, "project_id": sheets[first]}
    return events


def _mail_events(msg: InboundMessage, wf_name: str) -> list[dict]:
    """Only the attachments that did NOT become a run - those have their own
    line. An email whose every file was read adds nothing here."""
    quiet = [a for a in msg.attachments or [] if a.get("outcome") in ("skipped", "ignored", "unsure", "duplicate", "failed")]
    if msg.status == "processed" and not quiet:
        return []
    base = {"workflow_id": str(msg.workflow_id) if msg.workflow_id else None,
            "workflow_name": wf_name, "at": _iso(msg.created_at), "kind": "email"}
    if msg.status != "processed":
        return [{**base, "text": f"Email from {msg.from_addr} ({msg.subject!r}): {msg.error or msg.status}.",
                 "chip": "Not read", "tone": "grey", "action": "emails"}]
    label = {"skipped": "not for this workflow", "ignored": "ignored", "unsure": "needs you",
             "duplicate": "already received", "failed": "could not be read"}
    listing = "; ".join(
        f"{a.get('filename')} {label[a['outcome']]}" + (f" - {a.get('reason')}" if a.get("reason") else "")
        for a in quiet
    )
    needs = any(a.get("outcome") == "unsure" for a in quiet)
    return [{**base, "text": f"Email from {msg.from_addr} ({msg.subject!r}): {listing}.",
             "chip": "Needs you" if needs else "No action needed",
             "tone": "amber" if needs else "grey", "action": "emails"}]


@router.get("")
async def activity(
    workflow_id: Optional[str] = None,
    days: int = 7,
    kind: Optional[str] = None,
    q: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Events, newest first. `kind`: received | added | decision | undone |
    failed | email. `q` matches the text (a file name, a sender, an order id
    that appears in it)."""
    days = max(1, min(int(days), 365))
    since = datetime.utcnow() - timedelta(days=days)
    flows = (await db.execute(
        select(Workflow).where(Workflow.user_id == current_user.id)
    )).scalars().all()
    names = {w.id: w.name for w in flows}
    runs = (await db.execute(
        select(WorkflowRun).where(WorkflowRun.user_id == current_user.id)
    )).scalars().all()
    mails = (await db.execute(
        select(InboundMessage).where(InboundMessage.user_id == current_user.id)
    )).scalars().all()
    sheets = {
        str(i): str(p) for i, p in (await db.execute(
            select(Sheet.id, Sheet.project_id).where(Sheet.user_id == current_user.id)
        )).all()
    }

    events: list[dict] = []
    for r in runs:
        if workflow_id and str(r.workflow_id) != workflow_id:
            continue
        events += _run_events(r, names.get(r.workflow_id, "a deleted workflow"), sheets)
    for m in mails:
        if workflow_id and str(m.workflow_id) != workflow_id:
            continue
        events += _mail_events(m, names.get(m.workflow_id, "") if m.workflow_id else "")

    cutoff = since.isoformat()
    events = [e for e in events if e.get("at") and e["at"] >= cutoff]
    if kind:
        events = [e for e in events if e["kind"] == kind]
    if q and q.strip():
        needle = q.strip().lower()
        events = [e for e in events if needle in e["text"].lower()
                  or needle in (e.get("workflow_name") or "").lower()]
    events.sort(key=lambda e: e["at"], reverse=True)
    return {
        "events": events[:500],
        "total": len(events),
        "days": days,
        "workflows": [{"id": str(w.id), "name": w.name} for w in flows if w.kind == "pipeline"],
    }
