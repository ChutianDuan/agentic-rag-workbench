"""One agent turn shared by the JSON and SSE transports."""

import asyncio
import logging
from typing import Any

from application.rag.agent.orchestration_config import AgentEventSink
from application.rag.agent.orchestrator import AgentOrchestrator
from application.rag.modules.chat.repo import save_answer
from application.rag.modules.messages.repo import create_message, update_message_status


logger = logging.getLogger(__name__)


async def _fail_turn(user_message_id: int) -> None:
    try:
        await asyncio.to_thread(
            update_message_status, user_message_id, "FAILURE", expected_status="PROCESSING",
        )
    except Exception:
        logger.exception("failed to mark agent message %s as failed", user_message_id)


async def run_agent_turn(
    session_id: int,
    message: str,
    trace_id: str | None,
    event_sink: AgentEventSink | None = None,
) -> dict[str, Any]:
    question = message.strip()
    if not question:
        raise ValueError("message is required")
    creation = asyncio.create_task(asyncio.to_thread(
        create_message,
        session_id=session_id,
        role="user",
        content=question,
        status="PROCESSING",
        meta={"source": "agent_chat_stream" if event_sink else "agent_chat"},
    ))
    try:
        user = await asyncio.shield(creation)
    except asyncio.CancelledError:
        # Cancelling the coroutine cannot stop an INSERT already running in a thread.
        user = await creation
        await _fail_turn(user["message_id"])
        raise
    user_message_id = user["message_id"]
    try:
        result = await AgentOrchestrator().run(
            question=question,
            trace_id=trace_id,
            session_id=session_id,
            user_message_id=user_message_id,
            event_sink=event_sink,
        )
        citations = result.get("citations") or []
        retrieval = result.get("retrieval") or {}
        routing = result.get("routing") or {}
        meta = {
            "source": "agent",
            "answer_source": "agent",
            "user_message_id": user_message_id,
            "agent_run_id": result["run_id"],
            "steps_used": result.get("steps_used"),
            "citation_count": len(citations),
            "retrieval": retrieval,
            "routing": routing,
        }
        answer = await asyncio.to_thread(
            save_answer, session_id, result["answer"], meta, citations, user_message_id=user_message_id,
        )
    except (Exception, asyncio.CancelledError):
        await _fail_turn(user_message_id)
        raise
    return {
        "run_id": result["run_id"],
        "message_id": answer["message_id"],
        "answer": result["answer"],
        "citations": citations,
        "retrieval": retrieval,
        "routing": routing,
        "steps_used": meta["steps_used"],
    }
