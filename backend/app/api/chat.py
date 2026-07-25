"""
Chat session management endpoints.
GET  /api/chat/sessions          — list sessions for a sheet
GET  /api/chat/sessions/{id}/messages — load messages for a session (history view)
DELETE /api/chat/sessions/{id}   — delete session + cascade messages
PATCH  /api/chat/sessions/{id}   — rename session title
POST /api/chat/messages/{id}/results — attach real execution outcomes to a message
"""
import uuid
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import func, delete
from typing import Optional
from uuid import UUID

from app.db.session import get_db
from app.db.models import User, ChatSession, ChatMessage, SheetVersion
from app.api.auth import get_current_user

router = APIRouter()


# ── List sessions ─────────────────────────────────────────────────────────────

@router.get("/sessions")
async def list_sessions(
    sheet_id: Optional[str] = None,
    project_id: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return all sessions for the current user, newest first.
    Filter by sheet_id or project_id if provided.
    """
    query = select(ChatSession).where(ChatSession.user_id == current_user.id)

    if sheet_id:
        query = query.where(ChatSession.sheet_id == sheet_id)
    elif project_id:
        query = query.where(ChatSession.project_id == project_id)

    query = query.order_by(ChatSession.created_at.desc())
    result = await db.execute(query)
    sessions = result.scalars().all()

    # Get message counts for each session in one query
    session_ids = [s.id for s in sessions]
    counts: dict[UUID, int] = {}
    if session_ids:
        count_result = await db.execute(
            select(ChatMessage.session_id, func.count(ChatMessage.id).label("cnt"))
            .where(ChatMessage.session_id.in_(session_ids))
            .group_by(ChatMessage.session_id)
        )
        for row in count_result:
            counts[row.session_id] = row.cnt

    return [
        {
            "id": str(s.id),
            "title": s.title or "New conversation",
            "sheet_id": str(s.sheet_id) if s.sheet_id else None,
            "project_id": str(s.project_id) if s.project_id else None,
            "created_at": s.created_at.isoformat(),
            "message_count": counts.get(s.id, 0),
        }
        for s in sessions
    ]


# ── Get messages for a session ────────────────────────────────────────────────

@router.get("/sessions/{session_id}/messages")
async def get_session_messages(
    session_id: UUID,
    limit: int = 20,
    before_id: Optional[str] = None,  # for "load earlier" pagination
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return messages for a session (newest page = last `limit` messages).
    Pass `before_id` to paginate backwards (load earlier messages).
    """
    # Verify session belongs to user
    sess_result = await db.execute(
        select(ChatSession).where(
            ChatSession.id == session_id,
            ChatSession.user_id == current_user.id,
        )
    )
    session = sess_result.scalars().first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    query = (
        select(ChatMessage)
        .where(ChatMessage.session_id == session_id)
        .order_by(ChatMessage.created_at.asc())
    )

    if before_id:
        # For "load earlier": fetch messages created before the oldest visible message
        pivot_result = await db.execute(
            select(ChatMessage.created_at).where(ChatMessage.id == before_id)
        )
        pivot_row = pivot_result.first()
        if pivot_row:
            query = query.where(ChatMessage.created_at < pivot_row[0])

    # Always get the last `limit` rows (tail of the ordered set)
    count_result = await db.execute(
        select(func.count(ChatMessage.id)).where(ChatMessage.session_id == session_id)
    )
    total = count_result.scalar() or 0

    result = await db.execute(query)
    all_messages = result.scalars().all()

    # Return only the last `limit` messages (most recent)
    messages_page = all_messages[-limit:] if not before_id else all_messages[-limit:]
    has_earlier = total > limit if not before_id else len(all_messages) > limit

    # SheetVersion ids for these messages — lets restored history show working
    # "Undo to this point" buttons (the linkage always existed in the DB, it
    # was just never surfaced to the client).
    version_map: dict = {}
    page_ids = [m.id for m in messages_page]
    if page_ids:
        version_result = await db.execute(
            select(SheetVersion.message_id, SheetVersion.id).where(
                SheetVersion.message_id.in_(page_ids)
            )
        )
        for message_id, version_id in version_result:
            version_map[message_id] = str(version_id)

    # Analytics sessions store the uploaded-file context in sheet_context_snapshot
    # (sheet sessions store {headers, row_count} there instead — .get() returns None)
    file_context = None
    if isinstance(session.sheet_context_snapshot, dict):
        file_context = session.sheet_context_snapshot.get("file_context")

    return {
        "session_id": str(session_id),
        "sheet_id": str(session.sheet_id) if session.sheet_id else None,
        "title": session.title or "New conversation",
        "total_count": total,
        "has_earlier": has_earlier,
        "file_context": file_context,
        "messages": [
            {
                "id": str(m.id),
                "role": m.role,
                "content": m.content or "",
                "actions_json": m.actions_json or [],
                "version_id": version_map.get(m.id),
                "created_at": m.created_at.isoformat(),
            }
            for m in messages_page
        ],
    }


# ── Attach execution results to a message ────────────────────────────────────
# The frontend executes actions and reports what ACTUALLY happened. Results
# are merged into actions_json items (shape stays a list, so existing history
# rendering keeps working) and ai.py includes them in conversation history —
# closing the write half of the feedback loop with zero extra model calls.

class ActionResult(BaseModel):
    action: str
    success: bool
    error: Optional[str] = None
    detail: Optional[str] = None  # quantitative outcome, e.g. "112 row(s) deleted"


class AttachResultsRequest(BaseModel):
    results: list[ActionResult]


@router.post("/messages/{message_id}/results")
async def attach_execution_results(
    message_id: UUID,
    body: AttachResultsRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    msg_result = await db.execute(
        select(ChatMessage)
        .join(ChatSession, ChatMessage.session_id == ChatSession.id)
        .where(
            ChatMessage.id == message_id,
            ChatSession.user_id == current_user.id,
        )
    )
    message = msg_result.scalars().first()
    if not message:
        raise HTTPException(status_code=404, detail="Message not found")

    actions = message.actions_json
    if not isinstance(actions, list) or not actions:
        return {"status": "no_actions"}

    # Merge by position — the executor runs actions in the order it received
    # them, which is the order they were stored.
    updated = []
    for i, action in enumerate(actions):
        if isinstance(action, dict) and i < len(body.results):
            r = body.results[i]
            action = {**action, "result": {"success": r.success, "error": r.error, "detail": r.detail}}
        updated.append(action)

    message.actions_json = updated
    await db.commit()
    return {"status": "attached", "count": min(len(actions), len(body.results))}


# ── Delete session ────────────────────────────────────────────────────────────

@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(
    session_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a session and cascade-delete all its messages."""
    sess_result = await db.execute(
        select(ChatSession).where(
            ChatSession.id == session_id,
            ChatSession.user_id == current_user.id,
        )
    )
    session = sess_result.scalars().first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    # Delete messages first (no DB-level cascade configured)
    await db.execute(
        delete(ChatMessage).where(ChatMessage.session_id == session_id)
    )
    await db.delete(session)
    await db.commit()


# ── Rename session ────────────────────────────────────────────────────────────

class PatchSessionRequest(BaseModel):
    title: str


@router.patch("/sessions/{session_id}")
async def rename_session(
    session_id: UUID,
    body: PatchSessionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Rename a session's title."""
    sess_result = await db.execute(
        select(ChatSession).where(
            ChatSession.id == session_id,
            ChatSession.user_id == current_user.id,
        )
    )
    session = sess_result.scalars().first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    session.title = body.title[:80]  # cap at 80 chars
    await db.commit()
    return {"id": str(session.id), "title": session.title}
