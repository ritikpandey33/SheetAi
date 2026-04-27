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
from app.ai.validators import validate_actions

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
    if not has_actions or not sheet.sheet_data:
        return None

    # Enforce max 50 versions per sheet — delete oldest if over limit
    count_result = await db.execute(
        select(func.count(SheetVersion.id)).where(SheetVersion.sheet_id == sheet.id)
    )
    count = count_result.scalar() or 0

    if count >= 50:
        oldest_result = await db.execute(
            select(SheetVersion)
            .where(SheetVersion.sheet_id == sheet.id)
            .order_by(SheetVersion.created_at.asc())
            .limit(count - 49)
        )
        for old_version in oldest_result.scalars().all():
            await db.delete(old_version)

    # Create with message_id=None — FK is nullable.
    # We link it to the assistant message AFTER that message is flushed.
    version = SheetVersion(
        id=uuid.uuid4(),
        sheet_id=sheet.id,
        message_id=None,
        sheet_data=sheet.sheet_data,
    )
    db.add(version)
    await db.flush()  # persists the version row; FK violation avoided (message not yet inserted)
    return version


# ── Pydantic models ───────────────────────────────────────────────────────────

class SheetContext(BaseModel):
    headers: list[str] = Field(default_factory=list)
    sample_rows: list[list[str]] = Field(default_factory=list)


class ChatRequest(BaseModel):
    session_id: Optional[str] = None
    sheet_id: str
    message: str
    context: Optional[SheetContext] = None


class ActionItem(BaseModel):
    name: str
    params: dict


class ChatResponse(BaseModel):
    message_id: str
    session_id: str
    explanation: str
    actions: list[ActionItem]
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
        }

    history_result = await db.execute(
        select(ChatMessage)
        .where(ChatMessage.session_id == session.id)
        .where(ChatMessage.id != user_msg.id)
        .order_by(ChatMessage.created_at)
    )
    prior_messages = history_result.scalars().all()
    history = [
        {"role": msg.role, "content": msg.content}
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
        version_id=str(version.id) if version else None,  # frontend uses this for "↩ Undo" button
    )
