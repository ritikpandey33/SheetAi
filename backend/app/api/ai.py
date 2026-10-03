"""
POST /api/ai/chat — Main AI endpoint.
Receives user message + sheet context, calls GPT, validates response, persists chat, returns actions.

Phase 1 additions:
- Auto-title: generates session title from first user message
- sheet_context_snapshot: stored on session creation for future RAG filtering
"""
import asyncio
import uuid
import re
import json
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import func
from typing import Optional

from app.db.session import get_db, AsyncSessionLocal
from app.db.models import User, Sheet, ChatSession, ChatMessage
from app.api.auth import get_current_user
from app.ai.prompt_builder import build_prompt
from app.ai.planner import call_gpt, OnEvent
from app.ai.validators import validate_actions, SERVER_SIDE_TOOLS, FORMAT_ACTIONS
from app.ai.product_help import get_product_help
from app.ai.sheet_tools import render_attachments, render_profiles
from app.files.attachments import get_sheet_attachments
from app.ai.projection import (
    run_queries_base,
    get_base_projection,
    count_write_sql,
    is_write_sql,
    UnsafeSQLError,
)
from app.ai.sheet_writes import compute_write, WRITE_ACTIONS, WriteError
from app.db.delta_log import get_deltas, append_deltas
from app.files.base_reader import read_window

router = APIRouter()


# ── Helpers ───────────────────────────────────────────────────────────────────

def _generate_title(raw_message: str) -> str:
    """Generate a session title from the first user message.

    Rules (in order):
    1. Strip [Attached Document(s)...] prefix FIRST (before any truncation).
    2. Extract the 'User message:' part if present.
    3. Truncate to 45 chars.

    This ensures titles like "Add invoice rows to sheet" not "[Attached Documen".
    """
    text = raw_message.strip()

    # Strip [Attached Document...] block — everything up to and including "User message:"
    marker = "User message:"
    if text.startswith("[Attached Document"):
        idx = text.find(marker)
        if idx != -1:
            text = text[idx + len(marker):].strip()
        else:
            # No "User message:" found — strip the whole attached block
            text = re.sub(r"\[Attached Document[^\]]*\].*", "", text, flags=re.DOTALL).strip()

    # Truncate to 45 chars cleanly
    if len(text) > 45:
        text = text[:45].rstrip()

    return text or "New conversation"


_PHANTOM_DONE = re.compile(
    r"^\s*Done:.*?(?:\n|$)", re.IGNORECASE | re.MULTILINE
)


def _strip_phantom_completion(explanation: str, wrote: bool) -> str:
    """Remove a model-authored "Done: …" line from a base-sheet explanation.

    A completion claim is the SERVER's to make — it is the only party that knows
    whether a delta was appended. This is a safety net for one observed failure:
    the server's own "Done: Deleted column(s): X. You can undo this." note used
    to be concatenated into the message body, which put it into conversation
    history, and the model then reproduced it verbatim on a turn where it
    emitted no action at all. The history leak is fixed at the source; this
    catches any residue (old sessions, or a model imitating the phrasing) so a
    phantom "Done" can never reach the user.
    """
    if not explanation:
        return explanation
    cleaned = _PHANTOM_DONE.sub("", explanation).strip()
    if wrote:
        return cleaned or explanation
    if cleaned != explanation.strip():
        cleaned = (cleaned + "\n\nNo changes were made to the sheet.").strip()
    return cleaned


def _summarize_outcomes(actions_json) -> str:
    """One-line execution summary for conversation history, e.g.
    "[executed: set_cell OK, delete_column FAILED (column not found)]".
    Results are attached to actions_json items by the frontend after
    execution (chat.py results endpoint) — this is how the model learns on
    the NEXT turn what actually happened, without any extra model call."""
    if not isinstance(actions_json, list) or not actions_json:
        return ""
    parts = []
    any_result = False
    for a in actions_json:
        if not isinstance(a, dict):
            continue
        name = a.get("name", "action")
        result = a.get("result")
        if isinstance(result, dict):
            any_result = True
            if result.get("success"):
                detail = result.get("detail")
                parts.append(f"{name} OK ({detail})" if detail else f"{name} OK")
            else:
                err = result.get("error") or "failed"
                parts.append(f"{name} FAILED ({err})")
        else:
            parts.append(str(name))
    if not parts:
        return ""
    label = "executed" if any_result else "planned"
    return f"\n[{label}: " + ", ".join(parts) + "]"


# ── Pydantic models ───────────────────────────────────────────────────────────

class SheetContext(BaseModel):
    headers: list[str] = Field(default_factory=list)
    sample_rows: list[list[str]] = Field(default_factory=list)
    # True extent + active tab — the sample is a type hint, never the dataset
    total_rows: Optional[int] = None
    total_cols: Optional[int] = None
    sheet_name: Optional[str] = None
    # 1-based sheet row where the headers live (real exports carry junk rows
    # above the header — row 1 is NOT guaranteed to be it)
    header_row: Optional[int] = None
    # Columns with inconsistent value types (numbers + text mixed, or numbers
    # stored as text) — the model must inspect these before sorting/filtering
    mixed_type_columns: list[str] = Field(default_factory=list)


class ChatRequest(BaseModel):
    session_id: Optional[str] = None
    sheet_id: str
    message: str
    context: Optional[SheetContext] = None


class ActionItem(BaseModel):
    name: str
    params: dict


class DroppedAction(BaseModel):
    name: str
    reason: str


class ExecutedQuery(BaseModel):
    """A SQL query the model ran, surfaced to the user.

    Silent-wrong-answer is the P0 failure class; visible SQL turns a mystery
    into a debuggable bug. Never hide these, even on error.
    """
    purpose: str
    sql: str
    row_count: Optional[int] = None
    ms: Optional[float] = None
    error: Optional[str] = None


class ChatResponse(BaseModel):
    message_id: str
    session_id: str
    explanation: str
    actions: list[ActionItem]
    # SQL the model generated and ran for this turn (collapsed in the UI)
    executed_sql: list[ExecutedQuery] = []
    # Actions the validator refused (unsupported/unknown/malformed) — the
    # frontend shows these as failed chips so nothing is silently swallowed.
    dropped_actions: list[DroppedAction] = []
    # Model-written checklist for mutating/multi-step turns (transparency)
    plan: list[str] = []
    # True when a base-file sheet's data changed via delta this turn, so the
    # client must refresh its windowed view (undo available via /sheets/{id}/undo).
    data_changed: bool = False
    # SERVER-AUTHORED outcome of the writes this turn ("Done: …"). Kept out of
    # `explanation` on purpose: the model must never be able to produce this
    # sentence itself, and it must never enter conversation history as prose.
    write_summary: Optional[str] = None
    # The sheet's CURRENT formatting rules, whenever this turn changed them.
    # Rules, not cells: the renderer re-applies them to each band it paints.
    format_rules: Optional[list[dict]] = None


# ── Main endpoint ─────────────────────────────────────────────────────────────

@router.post("/chat", response_model=ChatResponse)
async def ai_chat(
    request: ChatRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _chat_turn(request, current_user, db)


@router.post("/chat/stream")
async def ai_chat_stream(
    request: ChatRequest,
    current_user: User = Depends(get_current_user),
):
    """The same turn as /chat, reported as it happens (server-sent events).

    Events, one JSON object per `data:` line:
      status   {text}               what the turn is doing now ("Running 2 queries…")
      thinking {text, new_part?}    the model's reasoning summary, in pieces
      text     {text}               the answer, in pieces
      reset    {}                   drop the answer text streamed so far (a retry
                                    or a tool round is starting; it was not the answer)
      step     {text, detail?, ok}  a query or change that ran, with its outcome
      done     {response}           the final ChatResponse — the authority; the
                                    streamed text is replaced by its explanation
      error    {status, detail}

    The turn runs in its own task with its own DB session, and is NOT
    cancelled if the browser goes away: a turn that has started writing must
    finish recording what it wrote.
    """
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(event: dict) -> None:
        await queue.put(event)

    async def run() -> None:
        try:
            async with AsyncSessionLocal() as db:
                result = await _chat_turn(request, current_user, db, emit)
            await queue.put({"type": "done", "response": result.model_dump()})
        except HTTPException as e:
            await queue.put({"type": "error", "status": e.status_code, "detail": str(e.detail)})
        except Exception as e:  # the stream must end with an answer, never hang
            print(f"[ai] stream turn failed: {type(e).__name__}: {e}")
            await queue.put({"type": "error", "status": 500, "detail": f"{type(e).__name__}: {e}"})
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
        body(),
        # text/event-stream is also what keeps GZipMiddleware from buffering it.
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _chat_turn(
    request: ChatRequest,
    current_user: User,
    db: AsyncSession,
    on_event: Optional[OnEvent] = None,
) -> ChatResponse:
    async def emit(event: dict) -> None:
        if on_event is not None:
            await on_event(event)

    # 1. Validate sheet exists and belongs to user
    result = await db.execute(
        select(Sheet).where(Sheet.id == request.sheet_id, Sheet.user_id == current_user.id)
    )
    sheet = result.scalars().first()
    if not sheet:
        raise HTTPException(status_code=404, detail="Sheet not found")

    # 2. Get or create chat session
    session = None
    if request.session_id:
        result = await db.execute(
            select(ChatSession).where(
                ChatSession.id == request.session_id,
                ChatSession.user_id == current_user.id,
            )
        )
        session = result.scalars().first()

    is_new_session = session is None
    if is_new_session:
        # Build sheet_context_snapshot for future RAG filtering
        snapshot = None
        if request.context:
            snapshot = {
                "headers": request.context.headers,
                "row_count": len(request.context.sample_rows),
            }
        session = ChatSession(
            id=uuid.uuid4(),
            project_id=sheet.project_id,
            user_id=current_user.id,
            sheet_id=sheet.id,
            type="sheet",
            sheet_context_snapshot=snapshot,
        )
        db.add(session)
        await db.flush()

    # 3. Save user message
    user_msg = ChatMessage(
        id=uuid.uuid4(),
        session_id=session.id,
        role="user",
        content=request.message,
    )
    db.add(user_msg)
    await db.flush()

    # 4. Auto-title: set on the FIRST user message of a new session
    if is_new_session and not session.title:
        session.title = _generate_title(request.message)

    # 5. Build prompt with sheet context + conversation history
    #
    # ONE full-data scan per turn, reused for both the prompt text and the
    # DuckDB projection's type schema (D7's three jobs, one pass). Off the
    # event loop: ~210ms of blocking CPU per message would stall every other
    # request on the worker at concurrency.
    # Base-file sheets have no document to profile; schema + stats come from the
    # base file (server truth). The client's getSheetContext only sees the ~2k
    # loaded window, so it cannot be trusted for size or full-column stats here.
    base_headers = [c.get("name") for c in (sheet.base_col_schema or [])]
    # Deltas at the START of this turn: reads (schema + run_sql) see the current
    # committed state. Writes later in the turn append on top.
    base_deltas = await get_deltas(db, sheet.id)
    # Extra tables the user attached to this sheet. Loaded into the same DuckDB
    # connection as `sheet`, so "match these against my vendor list" is a JOIN.
    base_attachments = await get_sheet_attachments(db, sheet.id)

    context_dict = None
    if sheet.base_file_url:
        await emit({"type": "status", "text": "Reading the sheet…"})
        _con, base_cols, base_meta = await asyncio.to_thread(
            get_base_projection, sheet.base_file_url, base_headers, sheet.name,
            base_deltas, base_attachments,
        )
        sample = await asyncio.to_thread(
            read_window, sheet.base_file_url, base_deltas, 0, 5, base_attachments
        )
        context_dict = {
            "headers": [c["header"] for c in base_cols],
            "sample_rows": sample.get("rows", []),
            "total_rows": base_meta.get("data_rows", 0),
            "total_cols": len(base_cols),
            "sheet_name": sheet.name,
            "header_row": 1,
            # Columns typed VARCHAR yet carrying some numbers = numbers-as-text.
            "mixed_type_columns": [
                c["header"] for c in base_cols
                if c["sql_type"] == "VARCHAR" and c["numeric"] > 0
            ],
            "column_profiles": render_profiles(base_cols, base_meta)
            + render_attachments(base_meta.get("attachments") or []),
        }
    history_result = await db.execute(
        select(ChatMessage)
        .where(ChatMessage.session_id == session.id)
        .where(ChatMessage.id != user_msg.id)
        .order_by(ChatMessage.created_at)
    )
    prior_messages = history_result.scalars().all()
    history = [
        {
            "role": msg.role,
            # Assistant turns carry their real execution outcomes so the
            # model knows on later turns what worked and what failed.
            "content": msg.content + (
                _summarize_outcomes(msg.actions_json) if msg.role == "assistant" else ""
            ),
        }
        for msg in prior_messages
        if msg.content
    ]

    messages = build_prompt(request.message, context_dict, history)

    # 6. Call GPT
    protocol_failed: Optional[str] = None
    await emit({"type": "status", "text": "Thinking…"})
    try:
        gpt_response = await call_gpt(messages, on_event)
        # The planner degrades to wrapping the model's prose when the model
        # can't produce valid JSON. That is an acceptable ANSWER to a question
        # and a silent failure for a COMMAND — carry the marker so the turn is
        # reported as degraded instead of passing for an ordinary reply.
        protocol_failed = gpt_response.pop("protocol_failed", None)
        if protocol_failed:
            print(f"[ai] PROTOCOL FAILURE: {protocol_failed}")
    except ValueError as e:
        error_msg = ChatMessage(
            id=uuid.uuid4(),
            session_id=session.id,
            role="assistant",
            content=f"Sorry, I had trouble processing that: {str(e)}",
        )
        db.add(error_msg)
        await db.commit()
        raise HTTPException(status_code=502, detail=str(e))

    # 7. Validate actions
    try:
        validated = validate_actions(gpt_response)
    except ValueError as e:
        error_msg = ChatMessage(
            id=uuid.uuid4(),
            session_id=session.id,
            role="assistant",
            content="I couldn't generate valid actions. Try rephrasing your request.",
        )
        db.add(error_msg)
        await db.commit()
        raise HTTPException(status_code=422, detail=str(e))

    # 7b. Server-side tool rounds — resolved HERE, never sent to the frontend.
    # Tools: get_product_help (product questions) and run_sql (generated SQL
    # over the DuckDB projection of the persisted sheet — the client flushes
    # autosave before chatting, so the DB copy is current). Up to 3 rounds so
    # a query can depend on a previous result; INDEPENDENT queries should be
    # batched into one run_sql call instead of spending a round each. Ordinary
    # turns with no tool calls cost zero extra model calls.
    sheet_name_ctx = request.context.sheet_name if request.context else None
    last_tool_results: list[str] = []
    executed_sql: list[dict] = []
    # Writes now happen INSIDE the tool loop, because a write is just a run_sql
    # query whose statement mutates. These therefore have to outlive the loop.
    data_changed = False
    write_summary: Optional[str] = None
    # What ACTUALLY ran, recorded on the message. This is the only success
    # record that exists for a base sheet, and it is what history replays —
    # never the model's own prose. See the "phantom Done" scar in decisions.md.
    write_outcomes: list[dict] = []
    applied: list[str] = []
    for _tool_round in range(3):
        tool_calls = [a for a in validated["actions"] if a["name"] in SERVER_SIDE_TOOLS]
        if not tool_calls:
            break

        n_queries = sum(
            len(c.get("params", {}).get("queries") or []) for c in tool_calls
            if c["name"] == "run_sql"
        )
        await emit({"type": "status", "text": (
            f"Running {n_queries} {'query' if n_queries == 1 else 'queries'}…"
            if n_queries else "Looking that up…"
        )})
        results: list[str] = []
        for call in tool_calls:
            name, params = call["name"], call.get("params", {})
            try:
                if name == "get_product_help":
                    output = get_product_help([params.get("topic", "")])
                    await emit({"type": "step", "text": "Read SheetAI's help", "ok": True})
                else:  # run_sql
                    queries = params.get("queries") or []
                    # One tool, both directions. A statement that mutates is
                    # split out here and committed as a delta; everything else
                    # is a read. The model does not choose which path it takes
                    # — the parser does, so it cannot smuggle a write through
                    # the read path or vice versa.
                    writes = [
                        q for q in queries if is_write_sql(q.get("sql", ""))
                    ]
                    reads = [q for q in queries if q not in writes]

                    parts: list[str] = []
                    if reads:
                        # The whole batch runs before the next model call —
                        # that, not concurrency, is what makes batching worth
                        # having.
                        out, records = await asyncio.to_thread(
                            run_queries_base,
                            sheet.base_file_url,
                            base_headers,
                            sheet.name,
                            base_deltas,
                            reads,
                            base_attachments,
                        )
                        executed_sql.extend(records)
                        for r in records:
                            await emit({
                                "type": "step",
                                "text": r.get("purpose") or "query",
                                "detail": (
                                    r["error"] if r.get("error")
                                    else f"{r['row_count']:,} row(s)" if r.get("row_count") is not None
                                    else None
                                ),
                                "ok": not r.get("error"),
                            })
                        parts.append(out)

                    for q in writes:
                        stmt = q.get("sql", "")
                        purpose = q.get("purpose") or "write"
                        try:
                            # Recompute against the latest deltas — each write
                            # builds on the one before it.
                            cur_deltas = await get_deltas(db, sheet.id)
                            count = await asyncio.to_thread(
                                count_write_sql,
                                sheet.base_file_url,
                                base_headers,
                                sheet.name,
                                cur_deltas,
                                stmt,
                            )
                            # A statement that changes nothing gets no delta and
                            # no "Done". Committing it would leave an undo entry
                            # for something that never happened, and report
                            # success for work not done — the same reason the
                            # deleted transform_column refused a no-op.
                            if count == 0:
                                parts.append(
                                    f"NO-OP — {purpose}: nothing matched, so "
                                    f"nothing was changed."
                                )
                                await emit({"type": "step", "text": purpose,
                                            "detail": "nothing matched — no change", "ok": True})
                                continue
                            # "matched" — SQL counts rows TOUCHED, not rows
                            # whose value differs. Saying "affected" reads as
                            # "changed" and overstates every normalisation.
                            summary = f"{purpose} — {count:,} row(s) matched"
                            # The delta stores the STATEMENT, not the rows it
                            # touched: a whole-column update is a few bytes
                            # instead of 100k values, and it replays exactly.
                            await append_deltas(db, sheet.id, [{
                                "op": "sql",
                                "payload": {"sql": stmt},
                                "summary": summary,
                            }])
                            applied.append(summary)
                            data_changed = True
                            # row_count must carry the AFFECTED count. Without
                            # it the UI renders "0 rows" next to a statement
                            # that changed 219 — the same query list that
                            # exists to make writes auditable then contradicts
                            # the server's own summary.
                            executed_sql.append({
                                "purpose": purpose, "sql": stmt, "row_count": count,
                            })
                            write_outcomes.append({
                                "name": "run_sql", "params": {"sql": stmt},
                                "result": {"success": True, "detail": summary},
                            })
                            parts.append(f"OK — {summary}")
                            await emit({"type": "step", "text": purpose,
                                        "detail": f"changed — {count:,} row(s) matched", "ok": True})
                        except (UnsafeSQLError, WriteError) as e:
                            await emit({"type": "step", "text": purpose,
                                        "detail": f"refused: {e}", "ok": False})
                            applied.append(f"couldn't apply {purpose}: {e}")
                            write_outcomes.append({
                                "name": "run_sql", "params": {"sql": stmt},
                                "result": {"success": False, "error": str(e)},
                            })
                            parts.append(f"REJECTED — {e}")
                        except Exception as e:  # a write bug must not kill the turn
                            await emit({"type": "step", "text": purpose,
                                        "detail": f"failed: {e}", "ok": False})
                            applied.append(f"error applying {purpose}: {e}")
                            write_outcomes.append({
                                "name": "run_sql", "params": {"sql": stmt},
                                "result": {"success": False, "error": str(e)},
                            })
                            parts.append(f"FAILED — {e}")

                    # A write invalidates the read snapshot this turn started
                    # with; later rounds must see the new state.
                    if writes and data_changed:
                        base_deltas = await get_deltas(db, sheet.id)
                    output = "\n\n".join(parts) if parts else "(no queries)"
            except Exception as e:  # a tool bug must not kill the turn
                output = f"{name} error: {e}"
            results.append(f"── {name} ──\n{output}" if name != "run_sql" else output)
        last_tool_results = results

        messages.append({"role": "assistant", "content": json.dumps(gpt_response)})
        messages.append({
            "role": "system",
            "content": (
                "TOOL RESULTS:\n" + "\n\n".join(results) + "\n\n"
                "Answer the user's question conversationally in the 'explanation' "
                "field using ONLY these results — never invent or extrapolate "
                "values they don't contain. Call another tool only if it is "
                "truly required to answer. Respond in the usual JSON format."
            ),
        })
        await emit({"type": "status", "text": "Reading the results…"})
        try:
            gpt_response = await call_gpt(messages, on_event)
            validated = validate_actions(gpt_response)
        except ValueError:
            # Follow-up call failed — degrade to serving the raw tool output
            # rather than erroring a turn that already produced useful info.
            validated = {
                "explanation": "Here's what I found:\n\n" + "\n\n".join(results),
                "actions": [],
                "dropped_actions": [],
            }
            break

    # Tool budget exhausted while the model STILL wants tools? Force one
    # final no-tools answer instead of returning its planning text as if it
    # were a result — that failure mode looked like the chat just stalling.
    if any(a["name"] in SERVER_SIDE_TOOLS for a in validated["actions"]):
        messages.append({"role": "assistant", "content": json.dumps(gpt_response)})
        messages.append({
            "role": "system",
            "content": (
                "TOOL BUDGET EXHAUSTED. Do NOT call any more tools. Answer the "
                "user's question NOW in the 'explanation' field using only the "
                "tool results already gathered above. If they are not enough "
                "to answer exactly, say so and state what you could determine. "
                "Return actions: []."
            ),
        })
        await emit({"type": "status", "text": "Writing the answer…"})
        try:
            gpt_response = await call_gpt(messages, on_event)
            validated = validate_actions(gpt_response)
        except ValueError:
            validated = {
                "explanation": (
                    "I couldn't finish answering within my tool budget. "
                    "Here's what I found so far:\n\n" + "\n\n".join(last_tool_results)
                ),
                "actions": [],
                "dropped_actions": [],
            }

    # Safety net: tool actions must never reach the client executor.
    validated["actions"] = [
        a for a in validated["actions"] if a["name"] not in SERVER_SIDE_TOOLS
    ]

    # ── Base-file sheets: DATA writes already happened, in the tool loop ──
    # A write is a run_sql statement that mutates, committed as a delta the
    # moment it ran. What is left here is the facade half: the client windowed
    # grid holds only ~2k rows, so formatting/structure on a base sheet would be
    # a phantom. It is dropped honestly rather than silently no-op'd.
    # append_rows is the one structured write the model still emits (rows
    # parsed from an uploaded document). Everything else it could send here
    # is presentation, which a windowed grid cannot honour.
    structured = [a for a in validated["actions"] if a["name"] in WRITE_ACTIONS]
    others = [a for a in validated["actions"] if a["name"] not in WRITE_ACTIONS]
    for a in structured:
        try:
            cur_deltas = await get_deltas(db, sheet.id)
            con, columns, _m = await asyncio.to_thread(
                get_base_projection,
                sheet.base_file_url, base_headers, sheet.name, cur_deltas,
                base_attachments,
            )
            entries, _count = await asyncio.to_thread(
                compute_write, con, columns, a["name"], a.get("params", {})
            )
            await append_deltas(db, sheet.id, entries)
            summary = next(
                (e["summary"] for e in entries if e.get("summary")), a["name"]
            )
            applied.append(summary)
            data_changed = True
            write_outcomes.append({
                "name": a["name"], "params": a.get("params", {}),
                "result": {"success": True, "detail": summary},
            })
        except Exception as e:  # a write bug must not kill the turn
            applied.append(f"couldn't apply {a['name']}: {e}")
            write_outcomes.append({
                "name": a["name"], "params": a.get("params", {}),
                "result": {"success": False, "error": str(e)},
            })
    # ── Formatting: kept as RULES on the sheet, applied by the renderer ──
    # Not data, so not SQL — and not per-cell either: the grid repaints a ~50
    # row band as you scroll, so a stored rule is re-evaluated against whatever
    # is on screen while a per-cell format would vanish on the next repaint.
    formats = [a for a in others if a["name"] in FORMAT_ACTIONS]
    unsupported = [a for a in others if a["name"] not in FORMAT_ACTIONS]

    if formats:
        rules = list(sheet.format_rules or [])
        for a in formats:
            new = {"action": a["name"], "params": a.get("params", {})}
            # A new rule REPLACES the one it supersedes rather than stacking on
            # top. "make that green instead" is one rule with a new colour, not
            # a second rule painted over the first — otherwise every restyle
            # leaves a dead rule that still runs on every band paint, and after
            # five colour changes the grid repaints itself five times.
            #
            # Same target = same action on the same subject: a highlight is
            # identified by its column+operator+value, a range format by its
            # range, and freeze/merge by being themselves.
            def target(r: dict) -> tuple:
                p = r.get("params") or {}
                if r["action"] == "highlight_rows_where":
                    return (r["action"], str(p.get("column")),
                            str(p.get("operator")), str(p.get("value")))
                if r["action"] in ("format_cells", "merge_cells"):
                    return (r["action"], str(p.get("range")))
                return (r["action"],)

            rules = [r for r in rules if target(r) != target(new)]
            rules.append(new)
            write_outcomes.append({
                "name": a["name"], "params": a.get("params", {}),
                "result": {"success": True, "detail": "formatting applied"},
            })
        sheet.format_rules = rules
        await db.commit()

    for a in unsupported:
        write_outcomes.append({
            "name": a["name"], "params": a.get("params", {}),
            "result": {"success": False,
                       "error": "not supported on large sheets yet"},
        })
    note_parts = []
    if applied:
        note_parts.append("Done: " + "; ".join(applied) + ". You can undo this.")
    if formats:
        note_parts.append(f"Applied {len(formats)} formatting change(s).")
    if unsupported:
        note_parts.append(
            "(Structural edits aren't available on large sheets yet.)"
        )
    # The outcome is returned and rendered SEPARATELY — it is deliberately not
    # concatenated into `explanation`. Putting it in the message body made it
    # part of conversation history, and the model learned to reproduce
    # "Done: Deleted column(s): X. You can undo this." as prose on a turn
    # where it emitted no action at all — a confident claim with no write
    # behind it. The success line must only ever be server-authored.
    write_summary = " ".join(note_parts) or None
    # Data actions never reach the facade; formatting is returned as RULES the
    # client applies to the painted band (and re-applies on every repaint).
    validated["actions"] = []
    format_rules = list(sheet.format_rules or [])

    validated["explanation"] = _strip_phantom_completion(
        validated["explanation"], data_changed
    )

    # A protocol failure is reported as a failed chip, NOT folded into the
    # explanation — putting it in the message body is what contaminated history
    # last time (D18). The model's prose is still shown, but it can no longer
    # pass for a completed action.
    if protocol_failed:
        validated.setdefault("dropped_actions", []).append({
            "name": "model response",
            "reason": (
                "the model replied with plain text instead of the required "
                "JSON, so NOTHING was run. Its message below is only text. "
                f"({protocol_failed})"
            ),
        })

    has_actions = len(validated["actions"]) > 0

    # 9. Save assistant message with actions
    assistant_msg = ChatMessage(
        id=uuid.uuid4(),
        session_id=session.id,
        role="assistant",
        content=validated["explanation"],
        # For base sheets `actions` is emptied (nothing goes to the facade), so
        # the server-verified write outcomes take its place — that is what
        # _summarize_outcomes replays into history, in an unmistakably
        # machine-voiced form the model cannot mistake for its own phrasing.
        actions_json=write_outcomes or validated["actions"],
    )
    db.add(assistant_msg)
    await db.flush()  # flush so assistant_msg.id is now in chat_messages


    await db.commit()

    return ChatResponse(
        message_id=str(assistant_msg.id),
        session_id=str(session.id),
        explanation=validated["explanation"],
        actions=[ActionItem(**a) for a in validated["actions"]],
        executed_sql=[ExecutedQuery(**q) for q in executed_sql],
        dropped_actions=[DroppedAction(**d) for d in validated.get("dropped_actions", [])],
        plan=validated.get("plan", []),
        data_changed=data_changed,
        write_summary=write_summary,
        format_rules=format_rules if formats else None,
    )
