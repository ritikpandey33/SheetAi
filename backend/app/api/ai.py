"""
POST /api/ai/chat — Main AI endpoint.
Receives user message + sheet context, calls GPT, validates response, persists chat, returns actions.

Phase 1 additions:
- Auto-title: generates session title from first user message
- SheetVersion snapshot: taken BEFORE assistant message is saved (strict order)
- sheet_context_snapshot: stored on session creation for future RAG filtering
"""
import uuid
import re
import json
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import func
from typing import Optional

from app.db.session import get_db
from app.db.models import User, Sheet, ChatSession, ChatMessage, SheetVersion
from app.api.auth import get_current_user
from app.ai.prompt_builder import build_prompt
from app.ai.planner import call_gpt
from app.ai.validators import validate_actions, SERVER_SIDE_TOOLS
from app.ai.product_help import get_product_help
from app.ai.sheet_tools import read_range, aggregate
from app.db.version_utils import create_sheet_version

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


async def _maybe_snapshot_sheet(
    db: AsyncSession,
    sheet: Sheet,
    has_actions: bool,
) -> Optional["SheetVersion"]:
    """Create a SheetVersion snapshot BEFORE the assistant message is persisted.
    Only snapshots when the response contains actions (i.e., the sheet will change).
    Returns the SheetVersion object if created (caller links message_id after flush), else None.

    STRICT ORDER:
    1. Call this BEFORE adding the assistant ChatMessage.
    2. After flushing the assistant message, set version.message_id = assistant_msg.id
    """
    if not has_actions:
        return None
    # Shared helper enforces the retention cap; message_id linked after flush.
    return await create_sheet_version(db, sheet, message_id=None)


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
                parts.append(f"{name} OK")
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


class ChatResponse(BaseModel):
    message_id: str
    session_id: str
    explanation: str
    actions: list[ActionItem]
    # Actions the validator refused (unsupported/unknown/malformed) — the
    # frontend shows these as failed chips so nothing is silently swallowed.
    dropped_actions: list[DroppedAction] = []
    version_id: Optional[str] = None  # set when a SheetVersion snapshot was created


# ── Main endpoint ─────────────────────────────────────────────────────────────

@router.post("/chat", response_model=ChatResponse)
async def ai_chat(
    request: ChatRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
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
    context_dict = None
    if request.context:
        context_dict = {
            "headers": request.context.headers,
            "sample_rows": request.context.sample_rows,
            "total_rows": request.context.total_rows,
            "total_cols": request.context.total_cols,
            "sheet_name": request.context.sheet_name,
            "header_row": request.context.header_row,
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
    try:
        gpt_response = await call_gpt(messages)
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
    # Tools: get_product_help (product questions), read_range / aggregate
    # (real data from the persisted sheet — the client flushes autosave
    # before chatting, so the DB copy is current). Up to 2 rounds so the
    # model can e.g. read a range and then aggregate; ordinary turns with no
    # tool calls cost zero extra model calls.
    sheet_name_ctx = request.context.sheet_name if request.context else None
    for _tool_round in range(2):
        tool_calls = [a for a in validated["actions"] if a["name"] in SERVER_SIDE_TOOLS]
        if not tool_calls:
            break

        results: list[str] = []
        for call in tool_calls:
            name, params = call["name"], call.get("params", {})
            try:
                if name == "get_product_help":
                    output = get_product_help([params.get("topic", "")])
                elif name == "read_range":
                    output = read_range(sheet.sheet_data, params, sheet_name_ctx)
                else:  # aggregate
                    output = aggregate(sheet.sheet_data, params, sheet_name_ctx)
            except Exception as e:  # a tool bug must not kill the turn
                output = f"{name} error: {e}"
            results.append(f"── {name}({json.dumps(params)}) ──\n{output}")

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
        try:
            gpt_response = await call_gpt(messages)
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

    # Safety net: tool actions must never reach the client executor.
    validated["actions"] = [
        a for a in validated["actions"] if a["name"] not in SERVER_SIDE_TOOLS
    ]

    has_actions = len(validated["actions"]) > 0

    # 8. ── SNAPSHOT FIRST (strict order) ───────────────────────────────────────────
    # Create SheetVersion with message_id=None (FK is nullable).
    # We link it to the assistant message AFTER that message is flushed.
    version = await _maybe_snapshot_sheet(
        db=db,
        sheet=sheet,
        has_actions=has_actions,
    )
    # ── END SNAPSHOT ────────────────────────────────────────────────────

    # 9. Save assistant message with actions
    assistant_msg = ChatMessage(
        id=uuid.uuid4(),
        session_id=session.id,
        role="assistant",
        content=validated["explanation"],
        actions_json=validated["actions"],
    )
    db.add(assistant_msg)
    await db.flush()  # flush so assistant_msg.id is now in chat_messages

    # 10. Now that chat_messages row exists, link the version to it
    if version is not None:
        version.message_id = assistant_msg.id

    await db.commit()

    return ChatResponse(
        message_id=str(assistant_msg.id),
        session_id=str(session.id),
        explanation=validated["explanation"],
        actions=[ActionItem(**a) for a in validated["actions"]],
        dropped_actions=[DroppedAction(**d) for d in validated.get("dropped_actions", [])],
        version_id=str(version.id) if version else None,  # frontend uses this for "↩ Undo" button
    )
