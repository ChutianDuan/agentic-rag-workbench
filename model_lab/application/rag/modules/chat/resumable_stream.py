"""普通 Chat 的进程内续传缓存：后台线程生成，HTTP 连接按事件编号读取。"""

import logging
import time
from dataclasses import dataclass, field
from threading import Condition, RLock, Thread
from typing import Generator, List, Optional, Tuple

from application.rag.core.error_codes import ERR_STREAM_ABORTED
from application.rag.modules.chat.stream_event_builder import build_error_event
from application.rag.modules.chat.streaming_service import stream_chat_for_message
from application.rag.shared.sse import (
    add_sse_event_id,
    build_sse_comment,
    is_terminal_sse,
    parse_last_event_id,
    prune_completed_streams,
    resume_error,
    resume_requested,
)


logger = logging.getLogger(__name__)

STREAM_RESUME_TTL_SECONDS = 15 * 60
STREAM_HEARTBEAT_SECONDS = 15.0
MAX_COMPLETED_STREAMS = 128

StreamKey = Tuple[int, int, Optional[int], Tuple[int, ...], int]


@dataclass
class _ChatStreamState:
    """保存同一次请求的编号事件；Condition 协调生产线程与一个或多个连接读取者。"""

    key: StreamKey
    created_at: float
    updated_at: float
    next_event_id: int = 1
    events: List[Tuple[int, str]] = field(default_factory=list)
    completed_at: Optional[float] = None
    condition: Condition = field(default_factory=Condition)


_STREAMS: dict[StreamKey, _ChatStreamState] = {}
_STREAMS_LOCK = RLock()


def _stream_key(
    session_id: int,
    user_message_id: int,
    doc_id: Optional[int],
    doc_ids: List[int],
    top_k: int,
) -> StreamKey:
    return (session_id, user_message_id, doc_id, tuple(doc_ids), top_k)


def _append_event(state: _ChatStreamState, raw_event: str) -> None:
    """在锁内完成编号、缓存和通知，保证重连读到连续且不会重复生成的事件。"""
    with state.condition:
        event_id = state.next_event_id
        numbered_event = add_sse_event_id(raw_event, event_id)
        state.next_event_id += 1
        state.events.append((event_id, numbered_event))
        state.updated_at = time.monotonic()
        if is_terminal_sse(numbered_event):
            state.completed_at = state.updated_at
        state.condition.notify_all()


def _finish_state(state: _ChatStreamState) -> None:
    with state.condition:
        if state.completed_at is None:
            state.completed_at = time.monotonic()
        state.condition.notify_all()


def _run_stream(
    state: _ChatStreamState,
    session_id: int,
    doc_id: Optional[int],
    user_message_id: int,
    top_k: int,
    doc_ids: List[int],
) -> None:
    """独立消费业务生成器；即使没有客户端订阅，也继续生成、落库并缓存终止事件。"""
    terminal_emitted = False
    try:
        for raw_event in stream_chat_for_message(
            session_id=session_id,
            doc_id=doc_id,
            doc_ids=doc_ids,
            user_message_id=user_message_id,
            top_k=top_k,
        ):
            _append_event(state, raw_event)
            if is_terminal_sse(raw_event):
                terminal_emitted = True
                break
        if not terminal_emitted:
            _append_event(
                state,
                build_error_event("stream ended without a terminal event"),
            )
    except Exception as exc:
        logger.exception(
            "chat stream worker failed session_id=%s user_message_id=%s",
            session_id,
            user_message_id,
        )
        _append_event(state, build_error_event(str(exc)))
    finally:
        _finish_state(state)


def _get_or_start_stream_state(
    session_id: int,
    doc_id: Optional[int],
    user_message_id: int,
    top_k: int,
    doc_ids: List[int],
    last_event_id: Optional[str],
) -> _ChatStreamState | None:
    """依据消息 ID 和检索参数复用流；续传状态不存在时返回错误，禁止重新启动。"""
    key = _stream_key(session_id, user_message_id, doc_id, doc_ids, top_k)
    now = time.monotonic()
    with _STREAMS_LOCK:
        prune_completed_streams(_STREAMS, now, STREAM_RESUME_TTL_SECONDS, MAX_COMPLETED_STREAMS)
        existing = _STREAMS.get(key)
        if existing is not None:
            return existing

        if resume_requested(last_event_id):
            # A missing subscription must not create a producer or poison the registry.
            return None

        state = _ChatStreamState(key=key, created_at=now, updated_at=now)
        if any(other[:2] == key[:2] for other in _STREAMS):
            _append_event(state, build_error_event("user message already has different retrieval parameters"))
            return state

        try:
            worker = Thread(
                target=_run_stream,
                args=(state, session_id, doc_id, user_message_id, top_k, doc_ids),
                name=f"chat-stream-{user_message_id}",
                daemon=True,
            )
            worker.start()
        except (RuntimeError, OSError):
            logger.exception("cannot start chat stream worker for message %s", user_message_id)
            _append_event(state, build_error_event("failed to start chat stream worker"))
            return state
        _STREAMS[key] = state
        return state


def stream_resumable_chat(
    session_id: int,
    doc_id: Optional[int],
    user_message_id: int,
    top_k: int,
    doc_ids: Optional[List[int]] = None,
    last_event_id: Optional[str] = None,
) -> Generator[str, None, None]:
    """从 Last-Event-ID 之后读取缓存，等待新事件时发送心跳；连接与生产线程分别存活。"""
    normalized_doc_ids = list(doc_ids or [])
    state = _get_or_start_stream_state(
        session_id=session_id,
        doc_id=doc_id,
        doc_ids=normalized_doc_ids,
        user_message_id=user_message_id,
        top_k=top_k,
        last_event_id=last_event_id,
    )
    cursor = parse_last_event_id(last_event_id)
    if state is None:
        error = "stream resume state expired"
    else:
        with state.condition:
            error = resume_error(last_event_id, len(state.events), state.completed_at is not None)
    if error:
        yield add_sse_event_id(build_error_event(error, ERR_STREAM_ABORTED), cursor + 1)
        return

    while True:
        heartbeat = False
        with state.condition:
            while len(state.events) <= cursor and state.completed_at is None:
                if not state.condition.wait(timeout=STREAM_HEARTBEAT_SECONDS):
                    heartbeat = True
                    break

            # IDs are consecutive from 1. Read only the suffix we have not sent yet.
            pending = state.events[cursor:]
            completed = state.completed_at is not None

        if heartbeat and not pending:
            yield build_sse_comment()
            continue

        # 释放状态锁后再向连接发送，避免客户端读取速度阻塞后台生成线程写入缓存。
        for event_id, raw_event in pending:
            cursor = event_id
            yield raw_event
            if is_terminal_sse(raw_event):
                return

        if completed:
            return


def _reset_chat_stream_registry_for_tests() -> None:
    with _STREAMS_LOCK:
        _STREAMS.clear()


__all__ = ["stream_resumable_chat"]
