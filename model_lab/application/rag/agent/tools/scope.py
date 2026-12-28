"""Bind the loaded session owner to a tool call without exposing it as a model argument."""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator


_tool_user: ContextVar[int | None] = ContextVar("agent_tool_user", default=None)


@contextmanager
def tool_user_scope(user_id: int | None) -> Iterator[None]:
    # Shared registry instances may run concurrently for different sessions.
    token = _tool_user.set(user_id)
    try:
        yield
    finally:
        _tool_user.reset(token)


def require_tool_user_id() -> int:
    user_id = _tool_user.get()
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("session user is required")
    return user_id
