"""
Building a workflow by describing it (D24).

"When Nordic Foods emails order confirmations, add each order to my Sales
sheet, skip ones I already have, and hold any where the ship date is before
the order date."

THE SHAPE
---------
Intent -> a structured draft -> the same deterministic pipeline as every other
workflow. The model's only job is to turn what was said into a DRAFT:

    {name, target_sheet_id, senders, auto_land, dedupe_key, rules (plain text),
     instructions}

It never writes SQL here and never activates anything. Each rule text goes
through the existing rule writer (`workflows.rule_from_text`), which writes
the condition once and proves it runs. The page shows the draft as "Here's
what I understood"; the user corrects it and presses Activate, which is the
ordinary create-pipeline call.

TRIED BEFORE IT IS TRUSTED
--------------------------
The user can drop one example file. It is staged like any incoming file and
the draft is run on it for real (`/try`): the same `check_rules` and
`plan_landing` a run uses, so "would add 6, skip 2, hold 1" is measured, not
guessed. Nothing is added to the target: a try never lands.

The draft itself lives in the page until Activate. The staged example is a
hidden sheet; it is deleted on Activate or Discard (`DELETE /sample/{id}`).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File as FastAPIFile, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import pipeline as pl
from app.ai.planner import call_gpt
from app.api.auth import get_current_user
from app.api.workflow_runs import (
    _DOCUMENTS,
    _WORK_DIR,
    _current_columns,
    _own_sheet,
    _stage_document,
    _stage_upload,
    accepts,
    file_ext,
)
from app.api.workflows import RuleFromText, rule_from_text
from app.db.cleanup import purge_sheets
from app.db.delta_log import get_deltas
from app.db.models import Project, Sheet, User, Workflow
from app.db.session import AsyncSessionLocal, get_db
from app.files.attachments import get_sheet_attachments

router = APIRouter()

_EMAIL = re.compile(r"^(@[\w.-]+\.\w+|[\w.+-]+@[\w.-]+\.\w+)$")

_SYSTEM = """You help a user set up a data workflow in SheetAI by talking. A workflow takes files as
they arrive (by email from listed senders, or dropped in by hand), checks every row against
rules, skips rows the sheet already has, and adds the rest to ONE of the user's sheets.

You maintain a DRAFT. Each turn, read the user's message, update the draft, and reply briefly.

Respond with a JSON object:
{"explanation": "<your reply to the user, 1-4 short sentences>",
 "actions": [{"name": "set_draft", "params": {
    "name": "<short name for the workflow, e.g. 'Nordic Foods orders -> Sales'>",
    "target_sheet_id": "<id of ONE sheet from YOUR SHEETS, or null if not clear yet>",
    "senders": ["<email address or @domain.com>", ...],
    "auto_land": true | false | null,
    "dedupe_key": ["<column of the target sheet>", ...],
    "rules": ["<one check in plain English>", ...],
    "instructions": "<ONLY what the user said about how to READ the documents - layout, which
        number is the total, one row per line item. '' if they said nothing like that. Never a
        restatement of the request>",
    "quick_replies": ["<up to 3 short answers the user might give next>"]
 }}]}

Rules for the draft:
- Always return the WHOLE draft, carrying over everything already in it that the user did not
  change. Never drop a rule or a sender unless the user asked to.
- target_sheet_id must be an id from YOUR SHEETS. Match by the sheet's name; if two could
  match, or none does, leave it null and ask which sheet.
- "rules" are checks a row must pass to be added, one per item, written as the user would say
  them ("ship date can't be before order date", "units sold must be above zero"). Do NOT put
  the duplicate check in rules.
- "skip ones I already have" / "no duplicates" means dedupe_key: choose the column(s) of the
  target sheet that identify a row (an order id, invoice number). If none is obvious, ask.
- senders: only addresses or @domains the user actually gave. A company name is not an
  address - ask for the email address.
- auto_land MUST be null until the user has said, in their own words, whether rows should be
  added automatically or only after they check. Never choose for them. While it is null, ask,
  with quick_replies ["Add them automatically", "After I check"].
- You cannot send emails, make reports, or schedule anything: those are not built yet. If
  asked, say so plainly and continue with what can be set up.

Your reply: say what you set or changed, then ask for the ONE most important missing thing
(the sheet, then the senders or "files dropped in by hand", then automatic vs. after a check).
When nothing is missing, say it is ready to activate, and that dropping an example file on
the left shows exactly what it would do. Never claim something ran or was tried: you do not
run anything."""


class Draft(BaseModel):
    name: str = ""
    target_sheet_id: Optional[str] = None
    senders: list[str] = []
    auto_land: Optional[bool] = None
    dedupe_key: list[str] = []
    # Each: {name, text, predicate_sql, severity, sample_check?, problem?}
    rules: list[dict] = []
    instructions: str = ""
    sample_sheet_id: Optional[str] = None
    # target column -> SQL over the incoming file (`s."Their Column"`). Only the
    # columns whose names differ; same-named columns match on their own.
    mapping: dict = {}


class ChatRequest(BaseModel):
    message: str
    history: list[dict] = []
    draft: Draft = Draft()


# ── The user's sheets, as the model sees them ────────────────────────────────

async def _sheet_list(db: AsyncSession, user: User) -> list[dict]:
    rows = (await db.execute(
        select(Sheet, Project.name)
        .join(Project, Project.id == Sheet.project_id)
        .where(Sheet.user_id == user.id, Sheet.hidden.is_(False), Sheet.base_file_url.isnot(None))
        .order_by(Sheet.updated_at.desc())
    )).all()
    return [
        {"id": str(s.id), "name": s.name, "project": pname,
         "columns": [c.get("name") for c in (s.base_col_schema or [])][:40]}
        for s, pname in rows[:60]
    ]


async def _columns_of(db: AsyncSession, user: User, sheet_id: Optional[str]) -> list[str]:
    """A sheet's CURRENT columns (after renames), or [] if it is not the user's."""
    if not sheet_id:
        return []
    try:
        sheet = await _own_sheet(db, user, sheet_id)
    except Exception:                                     # noqa: BLE001
        return []
    if sheet is None or not sheet.base_file_url:
        return []
    return await asyncio.to_thread(
        _current_columns, sheet.base_file_url, await get_deltas(db, sheet.id),
        await get_sheet_attachments(db, sheet.id),
    )


# ── Chat ─────────────────────────────────────────────────────────────────────

async def _apply(db: AsyncSession, user: User, old: Draft, params: dict, sheets: list[dict]) -> tuple[Draft, list[str]]:
    """The model's proposed draft, checked. Returns the new draft and notes
    about anything that had to be dropped - shown to the user, not hidden."""
    notes: list[str] = []
    ids = {s["id"] for s in sheets}
    target = params.get("target_sheet_id")
    target = str(target) if target and str(target) in ids else None

    senders = []
    for s in params.get("senders") or []:
        s = str(s).strip().lower()
        if _EMAIL.match(s):
            if s not in senders:
                senders.append(s)
        elif s:
            notes.append(f'"{s}" is not an email address, so it was not added as a sender.')

    target_cols = await _columns_of(db, user, target)
    key = [c for c in (params.get("dedupe_key") or []) if c in target_cols]
    dropped = [c for c in (params.get("dedupe_key") or []) if c not in target_cols]
    if dropped and target:
        notes.append("The duplicate check could not use " + ", ".join(map(str, dropped))
                     + ": the sheet has no such column.")

    # Rules: keep the ones already written, write the new ones, drop the removed.
    sample_cols = await _columns_of(db, user, old.sample_sheet_id)
    rule_cols = sample_cols or target_cols
    have = {str(r.get("text", "")).strip().lower(): r for r in old.rules}
    rules: list[dict] = []
    for text in params.get("rules") or []:
        text = str(text).strip()
        if not text:
            continue
        existing = have.get(text.lower())
        # A rule that failed to be written is tried again once columns are known.
        if existing and existing.get("predicate_sql"):
            rules.append(existing)
            continue
        if not rule_cols:
            rules.append({"id": uuid.uuid4().hex[:8], "name": text[:60], "text": text,
                          "predicate_sql": "", "severity": "block",
                          "problem": "Pick the sheet first, so this check knows the column names."})
            continue
        try:
            written = await rule_from_text(
                RuleFromText(
                    text=text, columns=rule_cols,
                    sample_sheet_id=UUID(old.sample_sheet_id or target) if (old.sample_sheet_id or target) else None,
                ),
                user, db,
            )
            rules.append({"id": uuid.uuid4().hex[:8], **written})
        except HTTPException as e:
            rules.append({"id": uuid.uuid4().hex[:8], "name": text[:60], "text": text,
                          "predicate_sql": "", "severity": "block", "problem": str(e.detail)})

    auto = params.get("auto_land")
    return Draft(
        name=str(params.get("name") or old.name or "")[:120],
        target_sheet_id=target,
        senders=senders,
        auto_land=auto if isinstance(auto, bool) else None,
        dedupe_key=key,
        rules=rules,
        instructions=str(params.get("instructions") or "")[:1500],
        # A different target makes the staged example meaningless.
        sample_sheet_id=old.sample_sheet_id if target == old.target_sheet_id else None,
        # The conversation does not touch the column match; a new target voids it.
        mapping=old.mapping if target == old.target_sheet_id else {},
    ), notes


@router.post("/chat")
async def builder_chat(
    request: ChatRequest,
    current_user: User = Depends(get_current_user),
):
    """One turn of the conversation. Streams the reply (status, thinking, text,
    reset) and ends with `done {explanation, draft, quick_replies, notes}`."""
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(event: dict) -> None:
        await queue.put(event)

    async def run() -> None:
        try:
            async with AsyncSessionLocal() as db:
                sheets = await _sheet_list(db, current_user)
                listing = "\n".join(
                    f'- id={s["id"]} | "{s["name"]}" in project "{s["project"]}" | columns: '
                    + ", ".join(map(str, s["columns"]))
                    for s in sheets
                ) or "(the user has no sheets yet - they must upload one first)"
                current = request.draft.model_dump()
                current["rules"] = [r.get("text") for r in request.draft.rules]
                current.pop("sample_sheet_id", None)
                current.pop("mapping", None)
                messages = [
                    {"role": "system", "content": _SYSTEM},
                    {"role": "system", "content": "YOUR SHEETS:\n" + listing},
                    {"role": "system", "content": "THE DRAFT SO FAR:\n" + json.dumps(current, ensure_ascii=False)},
                ]
                for turn in request.history[-14:]:
                    content = str(turn.get("content") or "")[:3000]
                    if content:
                        messages.append({
                            "role": "assistant" if turn.get("role") == "assistant" else "user",
                            "content": content,
                        })
                messages.append({"role": "user", "content": request.message})
                await emit({"type": "status", "text": "Thinking…"})
                answer = await call_gpt(messages, emit)

                params = next(
                    (a.get("params") or {} for a in answer.get("actions") or []
                     if a.get("name") == "set_draft"), None,
                )
                draft, notes = request.draft, []
                quick: list[str] = []
                if params is not None:
                    if params.get("rules"):
                        await emit({"type": "status", "text": "Writing the checks…"})
                    draft, notes = await _apply(db, current_user, request.draft, params, sheets)
                    quick = [str(q)[:60] for q in (params.get("quick_replies") or []) if str(q).strip()][:3]
                await emit({"type": "done", "response": {
                    "explanation": str(answer.get("explanation") or ""),
                    "draft": draft.model_dump(),
                    "quick_replies": quick,
                    "notes": notes,
                }})
        except HTTPException as e:
            await emit({"type": "error", "status": e.status_code, "detail": str(e.detail)})
        except Exception as e:                            # noqa: BLE001
            print(f"[workflow-builder] failed: {type(e).__name__}: {e}")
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


# ── A rule typed straight into the draft ─────────────────────────────────────

class RuleRequest(BaseModel):
    text: str
    target_sheet_id: str
    sample_sheet_id: Optional[str] = None


@router.post("/rule")
async def builder_rule(
    body: RuleRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Write one check, over the example file's columns when there is one."""
    cols = await _columns_of(db, current_user, body.sample_sheet_id) or await _columns_of(
        db, current_user, body.target_sheet_id
    )
    written = await rule_from_text(
        RuleFromText(text=body.text, columns=cols,
                     sample_sheet_id=UUID(body.sample_sheet_id or body.target_sheet_id)),
        current_user, db,
    )
    return {"id": uuid.uuid4().hex[:8], **written}


# ── An example file ──────────────────────────────────────────────────────────

@router.post("/sample")
async def builder_sample(
    target_sheet_id: str = Form(...),
    instructions: str = Form(""),
    file: UploadFile = FastAPIFile(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Stage an example file exactly as a real one would be - a PDF is read
    into the target's columns - without creating a workflow or a run."""
    filename = file.filename or "example.csv"
    if not accepts(filename):
        raise HTTPException(status_code=400, detail="Use a .csv, .xlsx, .xls, .pdf or an image (.png, .jpg).")
    data = await file.read()
    if len(data) > 50 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="That file is over 50 MB.")
    # A workflow that exists only for this call: the staging helpers read the
    # target and the document notes from one. It is never saved.
    shell = Workflow(user_id=current_user.id, name="draft", kind="pipeline",
                     targets=[{"sheet_id": target_sheet_id}],
                     source={"instructions": instructions}, rules=[], steps=[])
    ext = file_ext(filename)
    document = None
    if ext in _DOCUMENTS:
        staging, document = await _stage_document(db, current_user, shell, data, filename)
    else:
        os.makedirs(_WORK_DIR, exist_ok=True)
        src = os.path.join(_WORK_DIR, f"{uuid.uuid4().hex}.{ext}")
        try:
            with open(src, "wb") as out:
                out.write(data)
            staging = await _stage_upload(db, current_user, shell, src, filename, ext)
        finally:
            if os.path.exists(src):
                os.remove(src)
    await db.commit()
    return {
        "sample_sheet_id": str(staging.id),
        "filename": filename,
        "rows": staging.row_count,
        "columns": [c.get("name") for c in (staging.base_col_schema or [])],
        "document": document,
    }


@router.delete("/sample/{sheet_id}")
async def builder_discard_sample(
    sheet_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    sheet = (await db.execute(select(Sheet).where(
        Sheet.id == sheet_id, Sheet.user_id == current_user.id, Sheet.hidden.is_(True)
    ))).scalars().first()
    if sheet is not None:
        await purge_sheets(db, [sheet])
        await db.commit()
    return {"deleted": sheet is not None}


# ── Which incoming column fills which column of the sheet ────────────────────

_MAP_SYSTEM = """You match the columns of an incoming file to the columns of a target sheet.

Return ONLY a JSON object: {"mapping": {"<target column>": "<incoming column>" or null}}
Give an entry for EVERY target column listed. Choose the incoming column that holds the same
information, or null when none does. Go by meaning and by the sample values, not only by the
name: "Qty" is "Units Sold", "Order No." is "Order ID", "Price/unit" is "Unit Price". Use each
incoming column at most once. Never invent a column name - use the incoming names exactly."""


class MappingRequest(BaseModel):
    target_sheet_id: str
    sample_sheet_id: str


def _sample_values(url: str, deltas: list[dict]) -> dict[str, list[str]]:
    con = pl.open_sample_connection(url, deltas)
    try:
        return pl.sample_values(con)
    finally:
        con.close()


@router.post("/mapping")
async def builder_mapping(
    body: MappingRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Propose the column match between an example file and the target sheet.

    Same-named columns (ignoring case and spaces) match without any model.
    Only the leftovers are asked about, in one call, and every answer is
    checked against the real column names before it is returned - a proposal
    the user corrects in the page, never something applied silently.
    """
    from app.ai.llm_json import call_json
    from app.files.extract import UNVERIFIED

    target_cols = await _columns_of(db, current_user, body.target_sheet_id)
    sample = await _own_sheet(db, current_user, body.sample_sheet_id)
    if not target_cols or sample is None or not sample.base_file_url:
        raise HTTPException(status_code=400, detail="Pick the sheet and drop an example file first.")
    incoming = [c for c in await _columns_of(db, current_user, body.sample_sheet_id)
                if c not in (UNVERIFIED, "_source_file")]

    by_name = {c.strip().lower(): c for c in incoming}
    same = {t: by_name[t.strip().lower()] for t in target_cols if t.strip().lower() in by_name}
    left_targets = [t for t in target_cols if t not in same]
    left_incoming = [c for c in incoming if c not in same.values()]

    proposed: dict[str, str] = {}
    if left_targets and left_incoming:
        try:
            samples = await asyncio.to_thread(
                _sample_values, sample.base_file_url, await get_deltas(db, sample.id)
            )
        except Exception:                                 # noqa: BLE001
            samples = {}
        user = "\n".join([
            "TARGET COLUMNS TO FILL: " + json.dumps(left_targets, ensure_ascii=False),
            "INCOMING COLUMNS (with a few of their values):",
            *[f'- "{c}": ' + ", ".join(samples.get(c, [])[:4]) for c in left_incoming],
        ])
        try:
            parsed = await call_json([
                {"role": "system", "content": _MAP_SYSTEM},
                {"role": "user", "content": user},
            ])
            used: set[str] = set()
            for t, c in ((parsed or {}).get("mapping") or {}).items():
                if t in left_targets and isinstance(c, str) and c in left_incoming and c not in used:
                    proposed[t] = c
                    used.add(c)
        except Exception:                                 # noqa: BLE001
            proposed = {}   # no proposal is fine: the user matches them by hand

    return {
        "incoming_columns": incoming,
        "same_name": same,
        # target column -> incoming column, for the columns whose names differ
        "proposed": proposed,
        "unfilled": [t for t in left_targets if t not in proposed],
        "unused": [c for c in left_incoming if c not in proposed.values()],
    }


# ── Try the draft on the example ─────────────────────────────────────────────

class TryRequest(BaseModel):
    target_sheet_id: str
    sample_sheet_id: str
    dedupe_key: list[str] = []
    rules: list[dict] = []
    mapping: dict = {}


def _try(staging_url, staging_deltas, target_url, target_deltas, attachments, rules, target) -> dict:
    con = pl.open_run_connection(staging_url, staging_deltas, target_url, target_deltas, attachments)
    try:
        rows_in = int(con.execute("SELECT COUNT(*) FROM staging").fetchone()[0])
        results = pl.check_rules(con, rules)
        plan = pl.plan_landing(con, target)
        detail = pl.run_detail(con, target, rules, limit=60)
        return {"rows_in": rows_in, "rules": results, "plan": plan, "detail": detail}
    finally:
        con.close()


@router.post("/try")
async def builder_try(
    body: TryRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """What this draft would do with the example file. Measured by running the
    real checks and the real plan; nothing is added to the target."""
    target = await _own_sheet(db, current_user, body.target_sheet_id)
    sample = await _own_sheet(db, current_user, body.sample_sheet_id)
    if target is None or not target.base_file_url:
        raise HTTPException(status_code=400, detail="Pick the sheet this workflow fills first.")
    if sample is None or not sample.base_file_url:
        raise HTTPException(status_code=410, detail="The example file is no longer stored. Drop it in again.")
    rules = [r for r in body.rules if (r.get("predicate_sql") or "").strip()]
    try:
        out = await asyncio.to_thread(
            _try, sample.base_file_url, await get_deltas(db, sample.id),
            target.base_file_url, await get_deltas(db, target.id),
            await get_sheet_attachments(db, target.id),
            rules, {"mapping": body.mapping, "dedupe_key": body.dedupe_key},
        )
    except pl.PipelineError as e:
        raise HTTPException(status_code=422, detail=str(e))

    det = out["detail"]
    # One line per example row, in file order, with what would become of it.
    rows = (
        [{**r, "status": "add"} for r in det["to_add"]]
        + [{**r, "status": "duplicate", "failed": []} for r in det["duplicates"]]
        + [{**r, "status": "held"} for r in det["held"]]
    )
    rows.sort(key=lambda r: r["rowid"])
    return {
        "rows_in": out["rows_in"],
        "plan": out["plan"],
        "rules": out["rules"],
        "columns": det["columns"],
        "rows": rows,
        "sheet_name": target.name,
    }
