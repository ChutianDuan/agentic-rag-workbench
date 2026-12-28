import asyncio
import threading
from unittest.mock import AsyncMock

import pytest

from application.rag.agent import agent_runner, chat_service, orchestrator
from application.rag.agent.intent_router import RouteDecision
from application.rag.agent.memory import session as session_memory
from application.rag.agent.memory.schemas import SessionMemory
from application.rag.agent.streaming import agent_streaming_service as streaming
from application.rag.agent.tool_protocol import tool_error_result
from application.rag.agent.tools.local import citation_tools, document_tools, knowledge_tools
from application.rag.agent.tools.registry import ToolRegistry
from application.rag.agent.tools.scope import require_tool_user_id, tool_user_scope
from test_agent_orchestrator import FakeKnowledgeSearchTool, FakeTraceRecorder, _patch_trace, _tool_call
from test_agent_routing_transport import _parse_events
from test_agent_streaming_service import _patch_persistence


@pytest.mark.parametrize("max_steps, last_decision", [(1, "max_steps_final_answer"), (2, "final_answer")])
def test_stream_flushes_first_step_while_model_is_blocked(monkeypatch, max_steps, last_decision):
    streaming._reset_agent_stream_registry_for_tests()
    _patch_persistence(monkeypatch)
    recorder = FakeTraceRecorder()
    _patch_trace(monkeypatch, recorder)
    main_thread = threading.get_ident()
    workers = []

    def capture_thread(fn):
        def call(*args, **kwargs):
            workers.append(threading.get_ident())
            return fn(*args, **kwargs)

        return call

    for method in ("create_run", "create_step", "create_tool_call", "finish_tool_call", "finish_step", "finish_run"):
        monkeypatch.setattr(orchestrator.trace_service, method, capture_thread(getattr(recorder, method)))
    monkeypatch.setattr(session_memory, "load_session_memory", capture_thread(lambda **kw: SessionMemory(user_id=7)))
    monkeypatch.setattr(agent_runner, "route_question", AsyncMock(return_value=RouteDecision("fallback", "fallback", "test")))
    registry = ToolRegistry([FakeKnowledgeSearchTool()])
    agent = orchestrator.AgentOrchestrator(registry=registry, max_steps=max_steps)
    monkeypatch.setattr(chat_service, "AgentOrchestrator", lambda: agent)

    async def run():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        completed = threading.Event()

        def generate(messages, **kwargs):
            if not any(message["role"] == "tool" for message in messages):
                loop.call_soon_threadsafe(started.set)
                release.wait(timeout=2)
                completed.set()
                return {"tool_calls": [_tool_call({"query": "q"})], "latency_ms": 42}
            return {"answer": "answer", "latency_ms": 17}

        monkeypatch.setattr(orchestrator.llm_service, "generate_from_messages", capture_thread(generate))
        stream = streaming.stream_agent_chat(session_id=4, message="question", trace_id="slow-model")
        try:
            first = await anext(stream)
            await asyncio.wait_for(started.wait(), timeout=2)
            assert not completed.is_set()
        finally:
            release.set()
        return _parse_events([first] + [record async for record in stream])

    try:
        events = asyncio.run(run())
    finally:
        streaming._reset_agent_stream_registry_for_tests()

    assert main_thread not in workers
    assert events[0]["type"] == "agent_step" and events[0]["status"] == "RUNNING"
    assert events[-1]["type"] == "done"
    steps = [event for event in events if event["type"] == "agent_step" and event["status"] == "SUCCESS"]
    assert [(step["decision"], step["latency_ms"]) for step in steps] == [("tool_call", 42), (last_decision, 17)]
    assert [step["latency_ms"] for step in recorder.finished_steps] == [42, 17]


def test_local_tool_queries_run_in_workers_with_the_session_owner(monkeypatch):
    calls = {}

    def stub(module, name, response):
        def perform_query(*args, **kwargs):
            calls[(module, name)] = (threading.get_ident(), require_tool_user_id())
            return response

        monkeypatch.setattr(module, name, perform_query)

    stub(document_tools, "get_document_by_id", {"id": 1, "filename": "paper"})
    stub(document_tools, "get_document_index_by_doc_id", {"chunk_count": 1})
    stub(citation_tools, "list_citations_by_message_ids", {})
    stub(knowledge_tools, "search_in_documents", {"hits": [{"chunk_id": 2, "doc_id": 1}]})
    stub(knowledge_tools, "get_document_by_id", {"id": 1, "filename": "paper"})

    async def run():
        with tool_user_scope(7):
            return await asyncio.gather(
                document_tools.GetDocumentDetailTool().run({"document_id": 1}),
                citation_tools.ListMessageCitationsTool().run({"message_id": 3}),
                knowledge_tools.KnowledgeSearchTool().run({"query": "q"}),
            )

    results = asyncio.run(run())
    assert all(result["ok"] for result in results)
    assert len(calls) == 5
    assert all(thread_id != threading.get_ident() and owner == 7 for thread_id, owner in calls.values())


def test_blocking_database_tool_times_out_without_losing_worker_user_scope(monkeypatch):
    release = threading.Event()
    observed_users = []

    def blocking_query(**kwargs):
        observed_users.append(require_tool_user_id())
        release.wait(timeout=2)
        observed_users.append(require_tool_user_id())
        return []

    monkeypatch.setattr(document_tools, "list_documents", blocking_query)
    tool = document_tools.ListReadyDocumentsTool(timeout_ms=100)
    agent = orchestrator.AgentOrchestrator(registry=ToolRegistry([tool]))
    runner = agent_runner.AgentRunExecutor(agent)
    runner.user_id = 7

    async def run():
        try:
            result = await runner._invoke_tool(tool.name, {})
            assert result == tool_error_result("tool timeout after 100ms")
            assert observed_users == [7]
            with pytest.raises(ValueError, match="session user is required"):
                require_tool_user_id()
        finally:
            release.set()

    asyncio.run(run())
    assert observed_users == [7, 7]
