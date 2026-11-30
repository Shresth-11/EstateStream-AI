import logging
import time
import uuid
from typing import Dict
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.schemas import ChatRequest, ChatResponse
from backend.services.conversation_service import persist_session
from voice.agent import AgentSession

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chat", tags=["Text Chat Agent"])

# In-memory active chat sessions
active_chat_sessions: Dict[str, AgentSession] = {}
session_start_times: Dict[str, float] = {}
session_last_seen: Dict[str, float] = {}
SESSION_IDLE_TIMEOUT_S = 30 * 60


async def _evict_idle_sessions(db: AsyncSession) -> None:
    """Persist and drop chats nobody has touched for a while, so memory doesn't grow forever
    and abandoned chats still show up in the dashboard."""
    now = time.time()
    for sid in [s for s, t in session_last_seen.items() if now - t > SESSION_IDLE_TIMEOUT_S]:
        session = active_chat_sessions.pop(sid, None)
        started = session_start_times.pop(sid, now)
        session_last_seen.pop(sid, None)
        if session is None:
            continue
        try:
            await persist_session(db, session, now - started)
        except Exception as e:
            logger.warning(f"Could not persist idle chat session {sid}: {e}")


@router.post("", response_model=ChatResponse)
async def chat_with_agent(
    payload: ChatRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Text-based qualification chat endpoint.
    Processes user turns, triggers function calling against PostgreSQL/SQLite,
    and saves the conversation record on conclusion.
    """
    await _evict_idle_sessions(db)
    session_id = payload.session_id or f"chat-{uuid.uuid4().hex[:12]}"

    if session_id not in active_chat_sessions:
        session = AgentSession(
            session_id=session_id,
            caller_phone=payload.caller_phone,
            caller_name=payload.caller_name,
        )
        # Pre-seed initial greeting in conversation
        await session.get_initial_greeting()
        active_chat_sessions[session_id] = session
        session_start_times[session_id] = time.time()
    else:
        session = active_chat_sessions[session_id]
    session_last_seen[session_id] = time.time()

    turn_result = await session.process_user_turn(
        user_text=payload.message,
        db=db,
    )

    # If call ended or escalated, persist conversation and clean up session
    if turn_result["call_ended"]:
        duration = time.time() - session_start_times.get(session_id, time.time())
        await persist_session(db, session, duration)
        active_chat_sessions.pop(session_id, None)
        session_start_times.pop(session_id, None)
        session_last_seen.pop(session_id, None)

    return ChatResponse(
        session_id=session_id,
        reply=turn_result["reply"],
        tools_called=turn_result["tools_called"],
        lead_saved=turn_result.get("lead_saved"),
        call_ended=turn_result["call_ended"],
        escalated=turn_result["escalated"],
    )
