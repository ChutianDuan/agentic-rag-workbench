"""Agent HTTP 适配层：校验会话、调用共用编排器、保存消息，并提供 Trace 查询。"""

from asyncio import to_thread
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Header
from fastapi.responses import StreamingResponse

from application.rag.agent.models import (
    get_agent_run,
    list_agent_steps,
    list_agent_tool_calls,
)
from application.rag.agent.chat_service import run_agent_turn
from application.rag.agent.orchestrator import AgentOrchestratorError
from application.rag.agent.schemas import AgentChatRequest, AgentStreamRequest
from application.rag.agent.streaming.agent_streaming_service import stream_agent_chat
from application.rag.core.error_codes import (
    ERR_INTERNAL_ERROR,
    ERR_INVALID_REQUEST,
    ERR_SESSION_NOT_FOUND,
)
from application.rag.core.errors import AppError, SessionNotFoundError
from application.rag.modules.sessions.repo import get_session_by_id
from application.rag.shared.common import api_response
from application.rag.shared.schemas import ApiResponse


router = APIRouter(prefix="/internal/agent", tags=["agent"])


def _ensure_session(session_id: int) -> Dict[str, Any]:
    session = get_session_by_id(session_id)
    if not session:
        raise SessionNotFoundError(ERR_SESSION_NOT_FOUND, "session not found")
    return session


def _serialize_row(row: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(row)
    for key, value in list(result.items()):
        if hasattr(value, "isoformat"):
            result[key] = value.isoformat()
    return result


def _steps_with_tool_calls(run_id: int) -> List[Dict[str, Any]]:
    tool_calls_by_step_id: Dict[int, List[Dict[str, Any]]] = {}
    for tool_call in list_agent_tool_calls(run_id):
        item = _serialize_row(tool_call)
        tool_calls_by_step_id.setdefault(item["step_id"], []).append(item)

    items = []
    for step in list_agent_steps(run_id):
        item = _serialize_row(step)
        item["tool_calls"] = tool_calls_by_step_id.get(item["id"], [])
        items.append(item)
    return items


@router.post("/chat/stream", response_class=StreamingResponse)
def agent_chat_stream(
    req: AgentStreamRequest,
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    _ensure_session(req.session_id)
    return StreamingResponse(
        stream_agent_chat(
            session_id=req.session_id,
            message=req.message,
            trace_id=req.trace_id,
            last_event_id=last_event_id,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/chat", response_model=ApiResponse)
async def agent_chat(req: AgentChatRequest):
    await to_thread(_ensure_session, req.session_id)
    try:
        result = await run_agent_turn(req.session_id, req.message, req.trace_id)
    except AgentOrchestratorError as exc:
        raise AppError(ERR_INTERNAL_ERROR, f"agent chat failed: {exc}", http_status=500) from exc

    fields = ("run_id", "message_id", "answer", "citations", "retrieval", "routing")
    return api_response({key: result[key] for key in fields})


@router.get("/runs/{run_id}", response_model=ApiResponse)
def get_agent_run_endpoint(run_id: int):
    row = get_agent_run(run_id)
    if not row:
        raise AppError(ERR_INVALID_REQUEST, "agent run not found", http_status=404)

    return api_response({"run": _serialize_row(row)})


@router.get("/runs/{run_id}/steps", response_model=ApiResponse)
def list_agent_run_steps_endpoint(run_id: int):
    row = get_agent_run(run_id)
    if not row:
        raise AppError(ERR_INVALID_REQUEST, "agent run not found", http_status=404)

    return api_response(
        {
            "run_id": run_id,
            "steps": _steps_with_tool_calls(run_id),
        }
    )
