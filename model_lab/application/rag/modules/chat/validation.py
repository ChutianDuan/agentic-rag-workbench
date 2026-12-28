from typing import Any, Dict, Tuple

from application.rag.core.error_codes import (
    ERR_INVALID_REQUEST,
    ERR_MESSAGE_NOT_FOUND,
    ERR_SESSION_NOT_FOUND,
)
from application.rag.core.errors import AppError
from application.rag.modules.messages.repo import get_message_by_id, update_message_status
from application.rag.modules.sessions.repo import get_session_by_id


def validate_chat_user_message(
    session_id: int,
    user_message_id: int,
) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
    session = get_session_by_id(session_id)
    if not session or type(session.get("user_id")) is not int or session["user_id"] <= 0:
        raise AppError(ERR_SESSION_NOT_FOUND, "session not found", http_status=404)

    user_message = get_message_by_id(user_message_id)
    if not user_message:
        raise AppError(ERR_MESSAGE_NOT_FOUND, "user message not found", http_status=404)

    if user_message.get("session_id") != session_id:
        raise AppError(ERR_INVALID_REQUEST, "user message does not belong to session")

    if user_message.get("role") != "user":
        raise AppError(ERR_INVALID_REQUEST, "message role must be user")

    question = str(user_message.get("content") or "").strip()
    if not question:
        raise AppError(ERR_INVALID_REQUEST, "user message content is empty")

    if user_message.get("status") != "PENDING":
        raise AppError(ERR_INVALID_REQUEST, "user message is not pending", http_status=409)

    return session, user_message, question


def claim_chat_user_message(session_id: int, user_message_id: int) -> tuple[dict, str]:
    """Only one worker may start a given user message, even across processes."""
    session, _, question = validate_chat_user_message(session_id, user_message_id)
    if not update_message_status(user_message_id, "PROCESSING", expected_status="PENDING"):
        raise AppError(ERR_INVALID_REQUEST, "user message is not pending", http_status=409)
    return session, question
