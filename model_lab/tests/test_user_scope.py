"""Session scope is derived server-side, independently of tool arguments or document IDs."""

import asyncio
import json
from contextlib import nullcontext
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from application.rag.agent import agent_runner, orchestrator
from application.rag.agent.intent_router import RouteDecision
from application.rag.agent.memory import updates
from application.rag.agent.tools import default_registry
from application.rag.api.v1.routers.retrieval_router import internal_search
from application.rag.core.errors import AppError
from application.rag.modules.chat import runtime_service, streaming_service, validation
from application.rag.modules.retrieval import service as retrieval
from application.rag.modules.retrieval.schemas import SearchRequest
from application.rag.modules.sessions import service as sessions
from test_current_schema import database


@pytest.fixture
def two_users(database, monkeypatch):
    for owner in (1, 2):
        database.execute("INSERT INTO sessions(id,user_id) VALUES (?,?)", (owner * 10, owner))
        database.execute(
            "INSERT INTO documents(id,user_id,filename,status,index_status) "
            "VALUES (?,?,?,'uploaded','indexed')",
            (owner, owner, f"file-{owner}"),
        )
        database.execute(
            "INSERT INTO document_indexes(doc_id,index_type,embedding_model,dimension,chunk_count) "
            "VALUES (?,'lancedb','model',2,1)",
            (owner,),
        )
        database.execute(
            "INSERT INTO doc_chunks(id,doc_id,chunk_index,text) VALUES (?,?,0,?)",
            (owner, owner, f"content-{owner}"),
        )
        database.execute(
            "INSERT INTO messages(id,session_id,role,content) VALUES (?,?,'assistant','answer')",
            (owner, owner * 10),
        )
        database.execute(
            "INSERT INTO citations(message_id,doc_id,chunk_id,chunk_index,snippet) VALUES (?,?,?,0,?)",
            (owner, owner, owner, f"snippet-{owner}"),
        )
    # An older incorrectly connected citation must not expose another user's document.
    database.execute("INSERT INTO citations(message_id,doc_id,chunk_id,snippet) VALUES (1,2,2,'foreign')")
    database.execute("INSERT INTO citations(message_id,doc_id,chunk_id,snippet) VALUES (1,1,2,'wrong chunk')")
    database.execute(
        "INSERT INTO messages(id,session_id,role,content,status) VALUES (3,10,'user','question','PENDING')"
    )
    monkeypatch.setattr(retrieval, "get_embedding_model_name", lambda: "model")
    monkeypatch.setattr(retrieval, "embed_query", Mock(return_value=[1, 0]))
    monkeypatch.setattr(retrieval, "record_request_metric", Mock())
    monkeypatch.setattr(retrieval, "rerank_hits", lambda **kwargs: (kwargs["hits"], {}))
    # Include out-of-scope hits and a mismatched chunk, as can happen after a stale restore.
    monkeypatch.setattr(retrieval, "search_lancedb_index", Mock(return_value=[
        {"doc_id": 1, "chunk_id": 1}, {"doc_id": 2, "chunk_id": 2}, {"doc_id": 1, "chunk_id": 2},
    ]))
    return database


@pytest.mark.parametrize(
    "request_ids", [{"doc_id": 2}, {"doc_id": 999}, {"doc_ids": [1, 2]}, {"doc_id": 2, "doc_ids": [1]}]
)
def test_explicit_foreign_ids_are_rejected_before_embedding(two_users, request_ids):
    with pytest.raises(AppError, match="document not found") as error:
        internal_search(SearchRequest(query="q", user_id=1, **request_ids))
    assert error.value.http_status == 404
    retrieval.embed_query.assert_not_called()
    retrieval.search_lancedb_index.assert_not_called()


@pytest.mark.parametrize("request_ids", [{}, {"doc_id": 1}, {"doc_ids": [1, 1]}])
def test_hydration_never_returns_unselected_mysql_chunks(two_users, request_ids):
    result = retrieval.search_in_documents("q", user_id=1, track_metric=False, **request_ids)
    assert result["doc_ids"] == [1]
    assert [hit["content"] for hit in result["hits"]] == ["content-1"]
    assert retrieval.search_lancedb_index.call_args.kwargs["doc_ids"] == [1]


def test_user_without_ready_documents_never_falls_back_to_another_owner(two_users):
    with pytest.raises(AppError, match="no ready document index"):
        internal_search(SearchRequest(query="q", user_id=3))
    retrieval.embed_query.assert_not_called()
    retrieval.search_lancedb_index.assert_not_called()


def test_agent_tools_isolate_concurrent_sessions_and_reject_spoofing(two_users, monkeypatch):
    monkeypatch.setattr(orchestrator, "trace_service", MagicMock())
    monkeypatch.setattr(updates, "maybe_enqueue_user_memory_update", lambda **kw: False)
    monkeypatch.setattr(agent_runner, "route_question", AsyncMock(return_value=RouteDecision("fallback", "fallback", "test")))
    calls = [
        ("list_ready_documents", {}),
        ("get_document_detail", {"document_id": 1}),
        ("list_message_citations", {"message_id": 1}),
        ("knowledge_search", {"query": "alpha"}),
        ("list_ready_documents", {"user_id": 2}),
    ]

    def generate(messages, **kwargs):
        if any(row["role"] == "tool" for row in messages):
            return {"answer": "done"}
        return {"tool_calls": [
            {"id": str(index), "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
            for index, (name, args) in enumerate(calls)
        ]}

    monkeypatch.setattr(orchestrator.llm_service, "generate_from_messages", generate)
    agent = orchestrator.AgentOrchestrator()

    async def run():
        return await asyncio.gather(*(agent.run("q", session_id=sid) for sid in (10, 20, None)))

    first, second, missing = asyncio.run(run())
    for owner, response in enumerate((first, second), 1):
        listed, detail, citations, knowledge, spoofed = [row["result"] for row in response["observations"]]
        assert [item["title"] for item in listed["data"]["documents"]] == [f"file-{owner}"]
        assert detail["ok"] == (owner == 1)
        assert [c["snippet"] for c in citations["data"]["citations"]] == (["snippet-1"] if owner == 1 else [])
        assert [item["content"] for item in knowledge["data"]["results"]] == [f"content-{owner}"]
        assert spoofed["ok"] is False
    assert not any(row["result"]["ok"] for row in missing["observations"])
    tool = default_registry.get("list_ready_documents")
    assert asyncio.run(tool.run({"user_id": 2}))["ok"] is False


@pytest.mark.parametrize("service", [runtime_service, streaming_service])
def test_implicit_chat_retrieval_and_saved_history_stay_in_scope(two_users, monkeypatch, service):
    monkeypatch.setattr(service, "track_session_activity", lambda **kwargs: nullcontext())
    monkeypatch.setattr(service, "record_request_metric", Mock())
    if service is streaming_service:
        generate = Mock(return_value=iter([{"type": "delta", "delta": "ok"}, {"type": "done", "answer": "ok"}]))
        monkeypatch.setattr(service, "stream_answer", generate)
        events = list(service.stream_chat_for_message(10, None, 3))
        assert json.loads(events[-1].removeprefix("data: "))["type"] == "done"
    else:
        generate = Mock(return_value={"answer": "ok"})
        monkeypatch.setattr(service, "generate_answer", generate)
        service.run_chat_for_message(10, None, 3)

    assert [chunk["content"] for chunk in generate.call_args.kwargs["chunks"]] == ["content-1"]
    history = sessions.list_messages_service(10)["items"]
    assert [item["snippet"] for item in history[0]["citations"]] == ["snippet-1"]
    assert [item["snippet"] for item in history[-1]["citations"]] == ["content-1"]


@pytest.mark.parametrize("service", [runtime_service, streaming_service])
def test_chat_rejects_foreign_documents_in_both_transports(two_users, monkeypatch, service):
    monkeypatch.setattr(service, "track_session_activity", lambda **kwargs: nullcontext())
    monkeypatch.setattr(service, "record_request_metric", Mock())
    if service is streaming_service:
        events = list(service.stream_chat_for_message(10, 2, 3))
        assert len(events) == 1 and '"type": "error"' in events[0] and "document not found" in events[0]
    else:
        with pytest.raises(AppError, match="document not found"):
            service.run_chat_for_message(10, 2, 3)
    retrieval.embed_query.assert_not_called()


def test_jobs_reject_foreign_documents_before_enqueue(two_users, monkeypatch):
    pytest.importorskip("celery")
    from application.rag.modules.chat import service

    queued = Mock()
    monkeypatch.setattr(service.chat_task, "apply_async", queued)
    with pytest.raises(AppError, match="document not found"):
        service.submit_chat_job(10, doc_ids=[1, 2], user_message_id=3)
    queued.assert_not_called()
    assert two_users.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"] == 0
    service.submit_chat_job(10, doc_ids=[1], user_message_id=3)
    queued.assert_called_once()


def test_session_without_user_never_falls_back_to_all_documents(two_users):
    two_users.execute("UPDATE sessions SET user_id=NULL WHERE id=10")
    with pytest.raises(AppError):
        validation.validate_chat_user_message(10, 3)
