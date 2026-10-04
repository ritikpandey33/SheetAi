"""
The assistant on the workflow screens.

It answers questions about workflows and the files that came into them -
"why was order 900000203 held?", "what is waiting for me?" - from the SAME
data the page shows: the workflow's setup, the measured run, the email. It is
read-only: it changes nothing, and when the user wants something changed it
says which button does that.

WHAT IT IS GIVEN
----------------
A context document built here, per scope, and nothing else:
  overview  every workflow in brief, what is waiting, the last 7 days
  workflow  that workflow's setup, rules in the user's words, recent files, recent emails
  run       the above in brief + the run measured now: rows to add, every held
            row with the rule it broke and the values involved, duplicates,
            and the email it arrived with

Built from facts, not from the model's memory of an earlier turn - so the
answer to "why was it held" is the rule and the two dates, not a guess.

The conversation is kept by the page and sent back each turn; nothing is
stored. It streams through the same planner call as the sheet chat (D25), so
the thinking and the answer arrive as they are written.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import pipeline as pl
from app.ai.planner import call_gpt
from app.api.auth import get_current_user
from app.api.workflow_runs import (
    _decisions,
    _own_sheet,
    _plan_targets,
    _run_or_404,
    _run_rules,
)
from app.api.workflows import _WAITING, _workflow_or_404
from app.db.models import InboundMessage, Sheet, User, Workflow, WorkflowRun
from app.db.session import AsyncSessionLocal, get_db

router = APIRouter()

_SYSTEM = """You are SheetAI's assistant on the Workflows screens. A workflow takes files as they
arrive (dropped in, or by email), checks every row against the user's rules, and adds the good
rows to a sheet. Rows that break a rule are HELD and never added without the user's say.

Answer the user's question using ONLY the CONTEXT below. It is the live state of what they are
looking at. Rules:
- Be specific: name the file, the row's identifying value, the rule in the user's words, and
  the actual values that broke it. Never invent a number, a row or a reason that is not in the
  context. If the context does not contain the answer, say so plainly.
- You cannot change anything. If the user wants something done, say which control on the page
  does it: "Fix the value", "Add anyway", "Leave it out", "Add N rows", "Undo last addition",
  "Edit setup", "Discard", "Process anyway".
- If asked to draft a message to a sender, write the draft; say that you cannot send it.
- Short and plain. No preamble. Use a short list when listing several things.

Respond with a JSON object: {"explanation": "<your answer, markdown allowed>", "actions": []}
"actions" is always an empty list."""


class AssistantRequest(BaseModel):
    workflow_id: Optional[str] = None
    run_id: Optional[str] = None
    message: str
    # The conversation so far, kept by the page: [{"role": "user"|"assistant", "content": "..."}]
    history: list[dict] = []


# ── Context ──────────────────────────────────────────────────────────────────

def _when(dt: Optional[datetime]) -> str:
    return dt.strftime("%d %b %Y %H:%M UTC") if dt else "unknown time"


def _run_line(r: WorkflowRun) -> str:
    rep = r.report or {}
    t = (rep.get("targets") or [{}])[0]
    added = sum(int(e.get("rows") or 0) for e in (r.landed or []))
    failing = [f"{x['name']} ({x['failing']})" for x in rep.get("rules") or [] if x.get("failing")]
    parts = [
        f"{r.source_filename or 'file'}",
        f"status={r.status}",
        f"arrived {_when(r.created_at)}",
        "by email" if r.inbound_message_id
        else f"uploaded through the link for {(rep.get('link') or {}).get('label')}" if rep.get("link")
        else "dropped in",
        f"rows in file={rep.get('rows_in', '?')}",
        f"added={added}",
        f"waiting to add={t.get('landing', 0)}",
        f"held={rep.get('held', 0)}",
        f"duplicates skipped={t.get('duplicates', 0)}",
    ]
    if failing:
        parts.append("rules broken: " + ", ".join(failing))
    if r.error:
        parts.append(f"error: {r.error}")
    return " | ".join(parts)


def _workflow_block(w: Workflow, sheet_names: dict) -> str:
    src = w.source or {}
    targets = [sheet_names.get(str(t.get("sheet_id")), "a deleted sheet") for t in (w.targets or [])]
    lines = [
        f"WORKFLOW: {w.name}",
        f"  adds rows to: {', '.join(targets) or '(no sheet)'}",
        "  adding: " + ("automatically when a file arrives" if w.auto_land else "only after the user clicks Add"),
    ]
    key = [c for t in (w.targets or []) for c in (t.get("dedupe_key") or [])]
    lines.append("  duplicate check on: " + (", ".join(key) if key else "(none)"))
    if src.get("email_enabled"):
        lines.append("  receives email from: " + (", ".join(src.get("allowed_senders") or []) or "(no senders listed)"))
    else:
        lines.append("  email: off (files are dropped in by hand)")
    if src.get("instructions"):
        lines.append(f"  the user's notes about its documents: {src['instructions']}")
    card = (src.get("card") or {}).get("text")
    if card:
        lines.append(f"  what the email router thinks it takes: {card}")
    rules = w.rules or []
    if rules:
        lines.append("  rules (a row that breaks one is held):")
        for r in rules:
            lines.append(f"    - {r.get('text') or r.get('name')}")
    else:
        lines.append("  rules: none")
    return "\n".join(lines)


async def _sheet_names(db: AsyncSession, flows: list[Workflow]) -> dict:
    ids = {t.get("sheet_id") for w in flows for t in (w.targets or []) if t.get("sheet_id")}
    if not ids:
        return {}
    rows = (await db.execute(select(Sheet.id, Sheet.name).where(Sheet.id.in_(ids)))).all()
    return {str(i): name for i, name in rows}


async def _overview_context(db: AsyncSession, user: User) -> str:
    flows = (await db.execute(
        select(Workflow).where(Workflow.user_id == user.id, Workflow.kind == "pipeline")
    )).scalars().all()
    runs = (await db.execute(
        select(WorkflowRun).where(WorkflowRun.user_id == user.id).order_by(WorkflowRun.created_at.desc())
    )).scalars().all()
    names = await _sheet_names(db, flows)
    wname = {w.id: w.name for w in flows}
    since = datetime.utcnow() - timedelta(days=7)
    recent = [r for r in runs if r.created_at and r.created_at >= since]
    out = [f"SCREEN: Workflows overview. {len(flows)} workflow(s)."]
    out += [_workflow_block(w, names) for w in flows]
    waiting = [r for r in runs if r.status in _WAITING]
    out.append(f"WAITING FOR THE USER ({len(waiting)}):")
    out += [f"  [{wname.get(r.workflow_id, '?')}] {_run_line(r)}" for r in waiting[:20]] or ["  nothing"]
    out.append(f"FILES IN THE LAST 7 DAYS ({len(recent)}):")
    out += [f"  [{wname.get(r.workflow_id, '?')}] {_run_line(r)}" for r in recent[:40]] or ["  none"]
    return "\n".join(out)


async def _workflow_context(db: AsyncSession, user: User, w: Workflow) -> str:
    names = await _sheet_names(db, [w])
    runs = (await db.execute(
        select(WorkflowRun).where(WorkflowRun.workflow_id == w.id).order_by(WorkflowRun.created_at.desc())
    )).scalars().all()
    mails = (await db.execute(
        select(InboundMessage).where(InboundMessage.workflow_id == w.id)
        .order_by(InboundMessage.created_at.desc()).limit(10)
    )).scalars().all()
    out = ["SCREEN: one workflow's home page.", _workflow_block(w, names)]
    out.append(f"FILES THIS WORKFLOW HAS RECEIVED ({len(runs)}), newest first:")
    out += [f"  {_run_line(r)}" for r in runs[:25]] or ["  none yet"]
    if mails:
        out.append("RECENT EMAILS:")
        for m in mails:
            out.append(f"  from {m.from_addr} | subject: {m.subject} | received {_when(m.received_at)} | {m.status}")
            for a in m.attachments or []:
                out.append(f"    attachment {a.get('filename')}: {a.get('outcome')}"
                           + (f" - {a.get('reason')}" if a.get("reason") else ""))
    return "\n".join(out)


def _row_text(row: dict, columns: list[str]) -> str:
    return "; ".join(f"{c}={row['values'].get(c)!r}" for c in columns)


async def _run_context(db: AsyncSession, user: User, run: WorkflowRun, w: Workflow) -> str:
    names = await _sheet_names(db, [w])
    out = ["SCREEN: one file that came into a workflow (the run page).", _workflow_block(w, names),
           "THIS FILE: " + _run_line(run)]
    if run.inbound_message_id:
        msg = (await db.execute(
            select(InboundMessage).where(InboundMessage.id == run.inbound_message_id)
        )).scalars().first()
        if msg is not None:
            out.append(f"IT ARRIVED IN AN EMAIL from {msg.from_addr}, subject: {msg.subject!r}, "
                       f"received {_when(msg.received_at)}.")
            if msg.body_text:
                out.append("EMAIL TEXT:\n" + msg.body_text[:1500])
            out.append("ATTACHMENTS OF THAT EMAIL:")
            for a in msg.attachments or []:
                out.append(f"  {a.get('filename')}: {a.get('outcome')}"
                           + (f" - {a.get('reason')}" if a.get("reason") else ""))
    log = (run.report or {}).get("log") or []
    if log:
        out.append("WHAT HAS BEEN DONE TO THIS FILE SO FAR (oldest first, times in UTC):")
        for e in log:
            extra = ", ".join(f"{k}={v}" for k, v in e.items() if k not in ("at", "action"))
            out.append(f"  {str(e.get('at'))[:19]} {e.get('action')} ({extra})")
    d = _decisions(run)
    if d["add"] or d["exclude"]:
        out.append(f"THE USER'S CHOICES SO FAR: {len(d['add'])} row(s) marked 'add anyway', "
                   f"{len(d['exclude'])} row(s) left out.")

    staging = await _own_sheet(db, user, run.staging_sheet_id)
    if staging is None or not staging.base_file_url:
        out.append("The incoming file itself is no longer stored, so its rows cannot be shown.")
        return "\n".join(out)
    try:
        measured = await _plan_targets(db, user, w, staging, fetch=False, run=run, detail=True)
    except pl.PipelineError as e:
        out.append(f"THE FILE COULD NOT BE CHECKED: {e}")
        return "\n".join(out)
    m = measured[0]
    plan, det = m["plan"], m["detail"]
    cols = det["columns"]
    out.append(
        f"MEASURED NOW: {m['rows_in']} row(s) in the file; {plan['landing']} will be added when the "
        f"user clicks Add; {plan['held']} held; {plan['duplicates']} skipped as duplicates; "
        f"{plan['left_out']} left out by the user; {plan['already_added']} already added earlier."
    )
    out.append("RULE RESULTS: " + "; ".join(
        f"{r['name']}: {r['failing']} failing" for r in m["rules"]) or "no rules")
    if det["held"]:
        out.append("HELD ROWS (not added):")
        for row in det["held"][:30]:
            why = "; ".join(
                f'breaks "{f["text"]}"' + (f" (cells: {', '.join(f['columns'])})" if f["columns"] else "")
                for f in row.get("failed") or []
            )
            out.append(f"  - {_row_text(row, cols)}\n    WHY: {why}")
    if det["to_add"]:
        out.append(f"ROWS THAT WILL BE ADDED (first {min(len(det['to_add']), 15)}):")
        out += [f"  - {_row_text(r, cols)}" for r in det["to_add"][:15]]
    if det["duplicates"]:
        out.append(f"SKIPPED AS DUPLICATES (same {', '.join(det['dedupe_key'])} already in the sheet):")
        out += [f"  - {_row_text(r, cols)}" for r in det["duplicates"][:10]]
    if det["left_out"]:
        out.append("LEFT OUT BY THE USER:")
        out += [f"  - {_row_text(r, cols)}" for r in det["left_out"][:10]]
    rules = _run_rules(w, staging)
    if any(r.get("id") == "_verified" for r in rules):
        out.append("This file is a document (PDF or image) read by the AI; every value was checked "
                   "against the document's text, and a row with a value not found there is held.")
    return "\n".join(out)


async def _context(db: AsyncSession, user: User, workflow_id: Optional[str], run_id: Optional[str]) -> str:
    if run_id:
        run = await _run_or_404(UUID(run_id), user, db)
        w = await _workflow_or_404(run.workflow_id, user, db)
        return await _run_context(db, user, run, w)
    if workflow_id:
        w = await _workflow_or_404(UUID(workflow_id), user, db)
        return await _workflow_context(db, user, w)
    return await _overview_context(db, user)


# ── What the panel shows before anything is asked ────────────────────────────

@router.get("/context")
async def assistant_context(
    workflow_id: Optional[str] = None,
    run_id: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The panel's context card and suggested questions. The suggestions are
    built from what is actually there - a question about held rows is only
    offered when rows are held."""
    if run_id:
        run = await _run_or_404(UUID(run_id), current_user, db)
        w = await _workflow_or_404(run.workflow_id, current_user, db)
        rep = run.report or {}
        t = (rep.get("targets") or [{}])[0]
        held = int(rep.get("held") or 0)
        suggestions = []
        if held:
            suggestions.append("Why " + ("was this row" if held == 1 else "were these rows") + " held?")
            if run.inbound_message_id:
                suggestions.append("Draft a reply asking the sender to correct it")
        if int(t.get("landing") or 0):
            suggestions.append("What will be added if I click Add?")
        if int(t.get("duplicates") or 0):
            suggestions.append("Which rows were skipped as duplicates?")
        suggestions.append("Show how the columns were matched")
        return {
            "title": run.source_filename or "This file",
            "detail": f"{w.name} · {rep.get('rows_in', 0)} row(s) found"
                      + (f" · {held} held" if held else ""),
            "placeholder": "Ask about this file…",
            "suggestions": suggestions[:4],
        }
    if workflow_id:
        w = await _workflow_or_404(UUID(workflow_id), current_user, db)
        runs = (await db.execute(
            select(WorkflowRun).where(WorkflowRun.workflow_id == w.id)
        )).scalars().all()
        waiting = sum(1 for r in runs if r.status in _WAITING)
        suggestions = ["What does this workflow check?"]
        if waiting:
            suggestions.append("What is waiting for me here?")
        if any(int((r.report or {}).get("held") or 0) for r in runs):
            suggestions.append("Why were rows held?")
        if (w.source or {}).get("email_enabled"):
            suggestions.append("What happened to the last email?")
        if runs:
            suggestions.append("Summarise what this workflow has done")
        return {
            "title": w.name,
            "detail": f"{len(runs)} file(s) received" + (f" · {waiting} waiting for you" if waiting else ""),
            "placeholder": "Ask about this workflow…",
            "suggestions": suggestions[:4],
        }
    flows = (await db.execute(
        select(Workflow).where(Workflow.user_id == current_user.id, Workflow.kind == "pipeline")
    )).scalars().all()
    runs = (await db.execute(
        select(WorkflowRun).where(WorkflowRun.user_id == current_user.id)
    )).scalars().all()
    waiting = sum(1 for r in runs if r.status in _WAITING)
    suggestions = ["What needs me today?"] if waiting else []
    if any(int((r.report or {}).get("held") or 0) for r in runs):
        suggestions.append("Why were rows held this week?")
    if flows:
        suggestions.append("What does each workflow do?")
        suggestions.append("Which senders feed which workflow?")
    return {
        "title": "Workflows overview",
        "detail": f"{len(flows)} workflow(s)" + (f" · {waiting} file(s) waiting for you" if waiting else ""),
        "placeholder": "Ask about your workflows…",
        "suggestions": suggestions[:4],
    }


# ── Ask ──────────────────────────────────────────────────────────────────────

@router.post("/stream")
async def assistant_stream(
    request: AssistantRequest,
    current_user: User = Depends(get_current_user),
):
    """One question, answered from the live context, streamed (server-sent
    events: status, thinking, text, reset, done {explanation}, error)."""
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(event: dict) -> None:
        await queue.put(event)

    async def run() -> None:
        try:
            await emit({"type": "status", "text": "Reading this screen…"})
            async with AsyncSessionLocal() as db:
                context = await _context(db, current_user, request.workflow_id, request.run_id)
            messages = [
                {"role": "system", "content": _SYSTEM},
                {"role": "system", "content": "CONTEXT (live):\n" + context},
            ]
            for turn in request.history[-12:]:
                role = "assistant" if turn.get("role") == "assistant" else "user"
                content = str(turn.get("content") or "")[:4000]
                if content:
                    messages.append({"role": role, "content": content})
            messages.append({"role": "user", "content": request.message})
            await emit({"type": "status", "text": "Thinking…"})
            answer = await call_gpt(messages, emit)
            await emit({"type": "done", "response": {"explanation": str(answer.get("explanation") or "")}})
        except HTTPException as e:
            await emit({"type": "error", "status": e.status_code, "detail": str(e.detail)})
        except Exception as e:                            # noqa: BLE001
            print(f"[workflow-assistant] failed: {type(e).__name__}: {e}")
            await emit({"type": "error", "status": 500, "detail": f"{type(e).__name__}: {e}"})
        finally:
            await queue.put(None)

    task = asyncio.create_task(run())

    async def body():
        while True:
            event = await queue.get()
            if event is None:
                break
            yield f"data: {json.dumps(event, default=str)}\n\n"
        await task

    return StreamingResponse(
        body(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
