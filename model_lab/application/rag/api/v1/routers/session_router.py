from fastapi import APIRouter, Query

from application.rag.modules.messages.schemas import (
    CreateMessageRequest,
    CreateMessageResponse,
    ListMessagesResponse,
    UpdateMessageStatusRequest,
    UpdateMessageStatusResponse,
)
from application.rag.modules.sessions.schemas import (
    CreateSessionRequest,
    CreateSessionResponse,
    ListSessionsResponse,
)
from application.rag.modules.sessions.service import (
    create_session_service,
    create_message_service,
    list_messages_service,
    list_sessions_service,
    update_session_message_status_service,
)
from application.rag.shared.common import api_response

router = APIRouter(prefix="/internal/sessions", tags=["sessions"])


@router.get("", response_model=ListSessionsResponse)
def list_sessions(
    user_id: int = Query(..., gt=0, le=2**63 - 1),
    limit: int = Query(50, ge=1, le=100),
):
    return api_response(list_sessions_service(user_id=user_id, limit=limit))


@router.post("", response_model=CreateSessionResponse)
def create_session(req: CreateSessionRequest):
    data = create_session_service(
        user_id=req.user_id,
        title=req.title,
    )
    return api_response(data)


@router.post("/{session_id}/messages", response_model=CreateMessageResponse)
def create_session_message(session_id: int, req: CreateMessageRequest):
    data = create_message_service(
        session_id=session_id,
        role=req.role,
        content=req.content,
        status=req.status,
    )
    return api_response(data)


@router.get("/{session_id}/messages", response_model=ListMessagesResponse)
def list_session_messages(session_id: int, limit: int = Query(100, ge=1, le=500)):
    data = list_messages_service(session_id=session_id, limit=limit)
    return api_response(data)


@router.post("/{session_id}/messages/{message_id}/status", response_model=UpdateMessageStatusResponse)
def update_session_message_status(
    session_id: int,
    message_id: int,
    req: UpdateMessageStatusRequest,
):
    data = update_session_message_status_service(
        session_id=session_id,
        message_id=message_id,
        status=req.status,
    )
    return api_response(data)
