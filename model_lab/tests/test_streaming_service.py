import json
from unittest.mock import Mock

import pytest

from application.rag.core.error_codes import ERR_INVALID_REQUEST
from application.rag.core.errors import AppError
from application.rag.modules.chat import runtime_service, stream_persistence, streaming_service, validation
from application.rag.modules.llm import service as llm_service
from application.rag.modules.tasks import repo as tasks
from test_current_schema import database


class _NullContext:
    def __enter__(self):
        return None

    def __exit__(self, exc_type, exc, tb):
        return False


def test_stream_chat_emits_error_event_when_validation_fails(monkeypatch):
    statuses = []
    metrics = []

    def reject_message(session_id, user_message_id):
        raise AppError(ERR_INVALID_REQUEST, "message role must be user")

    monkeypatch.setattr(
        streaming_service,
        "track_session_activity",
        lambda **kwargs: _NullContext(),
    )
    monkeypatch.setattr(
        streaming_service,
        "claim_chat_user_message",
        reject_message,
    )
    monkeypatch.setattr(
        streaming_service,
        "update_message_status",
        lambda message_id, status: statuses.append((message_id, status)),
    )
    monkeypatch.setattr(
        streaming_service,
        "record_request_metric",
        lambda **kwargs: metrics.append(kwargs),
    )

    events = list(
        streaming_service.stream_chat_for_message(
            session_id=10,
            doc_id=None,
            user_message_id=20,
            top_k=3,
        )
    )

    assert len(events) == 1
    assert events[0].startswith("data: ")
    assert '"type": "error"' in events[0]
    assert "message role must be user" in events[0]
    assert not statuses
    assert metrics[0]["request_type"] == "chat_stream"
    assert metrics[0]["status"] == "error"


@pytest.mark.parametrize("service", [streaming_service, runtime_service])
def test_wrong_session_does_not_modify_existing_message(monkeypatch, service):
    monkeypatch.setattr(validation, "get_session_by_id", lambda value: {"session_id": value, "user_id": 1})
    monkeypatch.setattr(validation, "get_message_by_id", lambda value: {"session_id": 17, "role": "user"})
    monkeypatch.setattr(service, "record_request_metric", Mock())
    update = Mock()
    monkeypatch.setattr(service, "update_message_status", update)

    if service is streaming_service:
        events = list(service.stream_chat_for_message(10, None, 20))
        assert len(events) == 1 and '"type": "error"' in events[0]
    else:
        with pytest.raises(AppError, match="does not belong"):
            service.run_chat_for_message(10, None, 20)
    update.assert_not_called()


@pytest.fixture
def chat(monkeypatch):
    hits = [
        {"doc_id": 1, "chunk_index": i - 1, "chunk_id": i, "score": i / 10, "text": text}
        for i, text in enumerate(["A", "A", "B"], 1)
    ]
    for service in (runtime_service, streaming_service):
        monkeypatch.setattr(service, "claim_chat_user_message", lambda **kwargs: ({"user_id": 1}, "question"))
        monkeypatch.setattr(service, "_retrieve_hits", lambda **kwargs: {"hits": hits})
        monkeypatch.setattr(service, "record_request_metric", Mock())
        monkeypatch.setattr(service, "update_message_status", Mock())
    monkeypatch.setattr(streaming_service, "list_messages_by_session_id", lambda **kwargs: [])
    save = Mock(return_value={"message_id": 40})
    monkeypatch.setattr(runtime_service, "save_answer", save)
    monkeypatch.setattr(stream_persistence, "save_answer", save)
    return save


@pytest.mark.parametrize("service", [streaming_service, runtime_service])
def test_saved_citations_match_prompt_after_deduplication(monkeypatch, chat, service):
    answer = {"answer": "answer", "usage": None}
    if service is streaming_service:
        generate = Mock(return_value=iter([{"type": "delta", "delta": "answer"}, {"type": "done", **answer}]))
        monkeypatch.setattr(service, "stream_answer", generate)
        events = list(service.stream_chat_for_message(10, 1, 20))
        result = json.loads(events[-1].removeprefix("data: "))["meta"]
    else:
        generate = Mock(return_value=answer)
        monkeypatch.setattr(service, "generate_answer", generate)
        result = service.run_chat_for_message(10, 1, 20)

    assert [chunk["chunk_id"] for chunk in generate.call_args.kwargs["chunks"]] == [1, 3]
    assert result["retrieved_count"] == result["citation_count"] == 2
    _, _, meta, citations = chat.call_args.args
    assert chat.call_args.kwargs == {"user_message_id": 20}
    assert meta["retrieved_count"] == meta["citation_count"] == 2
    assert [(item["rank"], item["chunk_id"]) for item in citations] == [(1, 1), (2, 3)]


def test_upstream_disconnect_does_not_persist_partial_answer(monkeypatch, chat):
    class IncompleteResponse(_NullContext):
        status_code = 200

        def __enter__(self):
            return self

        def iter_lines(self, **kwargs):
            yield 'data: {"choices":[{"delta":{"content":"partial"}}]}'
            yield ""

    monkeypatch.setattr(llm_service, "LLM_ENABLE", True)
    monkeypatch.setattr(llm_service, "LLM_PROVIDER", "local")
    monkeypatch.setattr(llm_service, "LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setattr(llm_service, "LLM_MODEL", "test-model")
    monkeypatch.setattr(llm_service, "LLM_MAX_GENERATION_ROUNDS", 1)
    monkeypatch.setattr(llm_service.http_client, "post", lambda *args, **kwargs: IncompleteResponse())
    monkeypatch.setattr(streaming_service, "CHAT_ENABLE_MOCK_FALLBACK", True)

    events = list(streaming_service.stream_chat_for_message(10, 1, 20))
    assert [json.loads(row.removeprefix("data: "))["type"] for row in events] == ["delta", "error"]
    streaming_service.update_message_status.assert_called_with(20, "FAILURE", expected_status="PROCESSING")
    chat.assert_not_called()


def test_long_session_limits_history_before_current_turn(monkeypatch, database):
    database.executescript("""
        INSERT INTO sessions(id,user_id) VALUES(10,1);
        INSERT INTO messages(id,session_id,role,content,status) VALUES
            (1,10,'user','q','SUCCESS'),
            (2,10,'assistant','earlier reply','SUCCESS'),
            (3,10,'user','failed','FAILURE'),
            (4,10,'user','unfinished','PROCESSING'),
            (5,10,'user','q','PENDING');
    """)
    database.executemany(
        "INSERT INTO messages(id,session_id,role,content,status) VALUES(?,10,'user',?,'SUCCESS')",
        [(i, f"later{i}") for i in range(6, 20)],
    )
    hit = {"doc_id": 1, "chunk_index": 0, "chunk_id": 1, "score": 0.9, "text": "text"}
    monkeypatch.setattr(streaming_service, "_retrieve_hits", Mock(return_value={"hits": [hit]}))
    monkeypatch.setattr(streaming_service, "record_request_metric", Mock())
    generate = Mock(return_value=iter([{"type": "done", "answer": "ok"}]))
    monkeypatch.setattr(streaming_service, "stream_answer", generate)
    events = list(streaming_service.stream_chat_for_message(10, 1, 5))
    assert '"type": "done"' in events[-1]
    messages = generate.call_args.kwargs["messages"]
    assert [m["content"] for m in messages if m["role"] != "system"] == ["q", "earlier reply", "q"]


def test_repeated_worker_delivery_does_not_regenerate_or_overwrite_task(monkeypatch, database):
    database.executescript("""
        INSERT INTO sessions(id,user_id) VALUES(10,1);
        INSERT INTO messages(id,session_id,role,content,status) VALUES(5,10,'user','q','PENDING');
    """)
    retrieve = Mock(return_value={"hits": []})
    monkeypatch.setattr(runtime_service, "_retrieve_hits", retrieve)
    monkeypatch.setattr(runtime_service, "record_request_metric", Mock())
    tasks.create_task_record("job", "chat_generate", "session", 10, "PENDING")
    result = runtime_service.run_chat_for_message(10, None, 5, celery_task_id="job")
    assert runtime_service.run_chat_for_message(10, None, 5, celery_task_id="job") == result
    assert tasks.get_task_by_celery_id("job")["state"] == "SUCCESS"
    tasks.create_task_record("other", "chat_generate", "session", 10, "PENDING")
    with pytest.raises(AppError, match="not pending"):
        runtime_service.run_chat_for_message(10, None, 5, celery_task_id="other")
    assert tasks.get_task_by_celery_id("other")["state"] == "FAILURE"
    assert database.execute("SELECT status FROM messages ORDER BY id").fetchall() == [
        {"status": "SUCCESS"}, {"status": "SUCCESS"}
    ]
    retrieve.assert_called_once()


def test_duplicate_delivery_cannot_fail_a_running_worker(monkeypatch, database):
    database.executescript("""
        INSERT INTO sessions(id,user_id) VALUES(10,1);
        INSERT INTO messages(id,session_id,role,content,status) VALUES(5,10,'user','q','PROCESSING');
    """)
    tasks.create_task_record(
        "job", "chat_generate", "session", 10, "PROGRESS", progress=60, meta={"user_message_id": 5}
    )
    before = tasks.get_task_by_celery_id("job")
    monkeypatch.setattr(runtime_service, "record_request_metric", Mock())
    with pytest.raises(AppError, match="not pending"):
        runtime_service.run_chat_for_message(10, None, 5, celery_task_id="job")
    assert tasks.get_task_by_celery_id("job") == before
    assert validation.get_message_by_id(5)["status"] == "PROCESSING"
