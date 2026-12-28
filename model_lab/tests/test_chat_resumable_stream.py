from threading import Event
from unittest.mock import Mock

from test_current_schema import database

from application.rag.modules.chat import resumable_stream, streaming_service
from application.rag.modules.chat.stream_event_builder import (
    build_delta_event,
    build_done_event,
)


def test_chat_stream_resumes_without_restarting_generation(monkeypatch):
    resumable_stream._reset_chat_stream_registry_for_tests()
    release = Event()
    calls = []

    def fake_stream_chat_for_message(**kwargs):
        calls.append(kwargs)
        yield build_delta_event("first", 1)
        assert release.wait(timeout=1)
        yield build_delta_event("second", 2)
        yield build_done_event({"assistant_message_id": 99})

    monkeypatch.setattr(
        resumable_stream,
        "stream_chat_for_message",
        fake_stream_chat_for_message,
    )

    first_stream = resumable_stream.stream_resumable_chat(
        session_id=1,
        doc_id=None,
        doc_ids=[],
        user_message_id=2,
        top_k=3,
    )
    first_event = next(first_stream)
    first_stream.close()
    release.set()

    resumed = list(
        resumable_stream.stream_resumable_chat(
            session_id=1,
            doc_id=None,
            doc_ids=[],
            user_message_id=2,
            top_k=3,
            last_event_id="1",
        )
    )

    try:
        assert first_event.startswith("id: 1\n")
        assert "id: 1\n" not in "".join(resumed)
        assert resumed[0].startswith("id: 2\n")
        assert resumed[1].startswith("id: 3\n")
        assert '"type": "done"' in resumed[1]
        assert len(calls) == 1
    finally:
        resumable_stream._reset_chat_stream_registry_for_tests()


def test_chat_stream_reports_expired_resume_state():
    resumable_stream._reset_chat_stream_registry_for_tests()
    try:
        events = list(
            resumable_stream.stream_resumable_chat(
                session_id=10,
                doc_id=None,
                doc_ids=[],
                user_message_id=20,
                top_k=3,
                last_event_id="7",
            )
        )
    finally:
        resumable_stream._reset_chat_stream_registry_for_tests()

    assert len(events) == 1
    assert events[0].startswith("id: 8\n")
    assert '"type": "error"' in events[0]
    assert "stream resume state expired" in events[0]


def test_repeated_expired_resume_returns_a_numbered_failure_each_time():
    resumable_stream._reset_chat_stream_registry_for_tests()
    for cursor in (7, 11):
        events = list(resumable_stream.stream_resumable_chat(10, None, 21, 3, last_event_id=str(cursor)))
        assert len(events) == 1
        assert events[0].startswith(f"id: {cursor + 1}\n")
        assert "stream resume state expired" in events[0]


def test_complete_stream_rejects_cursor_past_end_without_restarting(monkeypatch):
    resumable_stream._reset_chat_stream_registry_for_tests()
    calls = []

    def generate(**kwargs):
        calls.append(kwargs)
        yield build_delta_event("A\u2028B", 1)
        yield build_done_event()

    monkeypatch.setattr(resumable_stream, "stream_chat_for_message", generate)
    first = list(resumable_stream.stream_resumable_chat(1, None, 12, 3))
    assert '"event_id": 1' in first[0]
    for cursor in (2, 9):
        events = list(resumable_stream.stream_resumable_chat(1, None, 12, 3, last_event_id=str(cursor)))
        assert len(events) == 1
        assert events[0].startswith(f"id: {cursor + 1}\n")
        assert '"type": "error"' in events[0]
    assert len(calls) == 1
    resumable_stream._reset_chat_stream_registry_for_tests()


def test_repeated_subscriptions_share_the_original_producer_and_terminal(monkeypatch):
    monkeypatch.setattr(resumable_stream, "_STREAMS", {})
    release = Event()
    calls = []

    def generate(**kwargs):
        calls.append(kwargs)
        yield build_delta_event("first", 1)
        assert release.wait(timeout=3)
        yield build_done_event({"assistant_message_id": 12})

    monkeypatch.setattr(resumable_stream, "stream_chat_for_message", generate)
    first = resumable_stream.stream_resumable_chat(1, None, 11, 3, [4, 5])
    second = resumable_stream.stream_resumable_chat(1, None, 11, 3, [4, 5])
    try:
        head = next(first)
        assert next(second) == head
        for top_k, docs in [(5, [4, 5]), (3, [5, 4])]:
            [error] = resumable_stream.stream_resumable_chat(1, None, 11, top_k, docs)
            assert error.startswith("id: 1\n") and '"type": "error"' in error
    finally:
        release.set()
    tail = list(first)
    assert list(second) == tail
    assert len(tail) == 1 and '"type": "done"' in tail[0]
    for cursor in (None, "0", "1"):
        replay = list(resumable_stream.stream_resumable_chat(1, None, 11, 3, [4, 5], cursor))
        assert replay == ([head, *tail] if cursor != "1" else tail)
    assert len(calls) == 1


def test_thread_start_failure_ends_stream_and_allows_first_request_retry(monkeypatch):
    monkeypatch.setattr(resumable_stream, "_STREAMS", {})
    with monkeypatch.context() as patch:
        patch.setattr(resumable_stream.Thread, "start", Mock(side_effect=RuntimeError("no threads")))
        [error] = resumable_stream.stream_resumable_chat(1, None, 11, 3)
    assert error.startswith("id: 1\n") and '"type": "error"' in error
    assert not resumable_stream._STREAMS
    monkeypatch.setattr(resumable_stream, "stream_chat_for_message", lambda **kw: iter([build_done_event()]))
    [done] = resumable_stream.stream_resumable_chat(1, None, 11, 3)
    assert '"type": "done"' in done


def test_cache_eviction_never_restarts_consumed_user_message(monkeypatch, database):
    monkeypatch.setattr(resumable_stream, "_STREAMS", {})
    database.executescript("""
        INSERT INTO sessions(id,user_id) VALUES(7,1);
        INSERT INTO messages(id,session_id,role,content,status) VALUES(9,7,'user','q','PENDING');
    """)
    retrieve = Mock(return_value={"hits": []})
    monkeypatch.setattr(streaming_service, "_retrieve_hits", retrieve)
    monkeypatch.setattr(streaming_service, "record_request_metric", Mock())
    first = list(resumable_stream.stream_resumable_chat(7, None, 9, 3))
    assert '"type": "done"' in first[-1]
    assert list(resumable_stream.stream_resumable_chat(7, None, 9, 3)) == first

    monkeypatch.setattr(resumable_stream, "MAX_COMPLETED_STREAMS", 0)
    [expired] = resumable_stream.stream_resumable_chat(7, None, 9, 3, last_event_id="0")
    assert "stream resume state expired" in expired
    [duplicate] = resumable_stream.stream_resumable_chat(7, None, 9, 3)
    assert '"type": "error"' in duplicate and "not pending" in duplicate
    retrieve.assert_called_once()
    assert database.execute("SELECT role,status FROM messages ORDER BY id").fetchall() == [
        {"role": "user", "status": "SUCCESS"}, {"role": "assistant", "status": "SUCCESS"}
    ]
