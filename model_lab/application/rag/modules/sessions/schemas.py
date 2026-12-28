from typing import Optional

from pydantic import BaseModel, Field

from application.rag.modules.messages.schemas import (
    CitationItem,
    CreateMessageRequest,
    CreateMessageResponse,
    ListMessagesResponse,
    ListMessagesResponseData,
    MessageItem,
    UpdateMessageStatusRequest,
    UpdateMessageStatusResponse,
)
from application.rag.shared.schemas import ApiResponse


class CreateSessionRequest(BaseModel):
    user_id: int = Field(..., gt=0)
    title: Optional[str] = Field(default="New Session", max_length=255)


class SessionItem(BaseModel):
    session_id: int
    user_id: int
    title: str
    created_at: str


class CreateSessionResponse(ApiResponse):
    data: SessionItem


class RecentSessionItem(SessionItem):
    updated_at: str
    message_count: int


class ListSessionsResponseData(BaseModel):
    items: list[RecentSessionItem]


class ListSessionsResponse(ApiResponse):
    data: ListSessionsResponseData


__all__ = [
    "CitationItem",
    "CreateMessageRequest",
    "CreateMessageResponse",
    "CreateSessionRequest",
    "CreateSessionResponse",
    "ListMessagesResponse",
    "ListMessagesResponseData",
    "ListSessionsResponse",
    "ListSessionsResponseData",
    "MessageItem",
    "RecentSessionItem",
    "SessionItem",
    "UpdateMessageStatusRequest",
    "UpdateMessageStatusResponse",
]
