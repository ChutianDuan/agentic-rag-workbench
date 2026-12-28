import asyncio
import threading
from unittest.mock import Mock

import pytest

from application.rag.agent import chat_service
from application.rag.agent.streaming import agent_streaming_service
from application.rag.agent.tool_protocol import tool_success_result
from test_current_schema import database


class FakeAgentOrchestrator:
    async def run(
        self,
        question,
        trace_id=None,
        session_id=None,
        user_message_id=None,
        event_sink=None,
    ):
        await event_sink(
            {
                "type": "agent_step",
                "run_id": 501,
                "step_id": 601,
                "step_index": 0,
                "status": "RUNNING",
            }
        )
        await event_sink(
            {
                "type": "tool_call",
                "run_id": 501,
                "step_id": 601,
                "tool_call_id": "call_1",
                "tool_name": "knowledge_search",
                "arguments": {"query": question},
                "status": "RUNNING",
            }
        )
        await event_sink(
            {
                "type": "tool_result",
                "run_id": 501,
                "step_id": 601,
                "tool_call_id": "call_1",
                "tool_name": "knowledge_search",
                "result": tool_success_result({"total": 1}),
                "status": "SUCCESS",
            }
        )
        return {
            "run_id": 501,
            "answer": "Agent final answer.",
            "citations": [
                {
                    "doc_id": 7,
                    "chunk_id": 11,
                    "chunk_index": 0,
                    "score": 0.91,
                    "snippet": "架构说明",
                }
            ],
            "steps_used": 1,
        }


def _patch_persistence(monkeypatch):
    created_messages = []
    saved_citations = []

    def fake_create_message(session_id, role, content, status="SUCCESS", meta=None):
        message_id = 700 + len(created_messages) + 1
        row = {
            "message_id": message_id,
            "session_id": session_id,
            "role": role,
            "content": content,
            "status": status,
            "meta": meta or {},
        }
        created_messages.append(row)
        return row

    def fake_save_answer(session_id, content, meta, citations, *, user_message_id):
        user = next(row for row in created_messages if row["message_id"] == user_message_id)
        assert user["role"] == "user" and user["status"] == "PROCESSING"
        user["status"] = "SUCCESS"
        row = fake_create_message(session_id, "assistant", content, meta=meta)
        if citations:
            saved_citations.append({"message_id": row["message_id"], "hits": citations})
        return row

    monkeypatch.setattr(chat_service, "create_message", fake_create_message)
    monkeypatch.setattr(chat_service, "save_answer", fake_save_answer)
    return created_messages, saved_citations


def test_stream_agent_chat_emits_steps_answer_and_terminal_event(monkeypatch):
    agent_streaming_service._reset_agent_stream_registry_for_tests()
    created_messages, saved_citations = _patch_persistence(monkeypatch)
    monkeypatch.setattr(
        chat_service,
        "AgentOrchestrator",
        FakeAgentOrchestrator,
    )

    async def collect_events():
        return [
            event
            async for event in agent_streaming_service.stream_agent_chat(
                session_id=1,
                message="hello", trace_id="case-1",
            )
        ]

    try:
        raw_stream = "".join(asyncio.run(collect_events()))
    finally:
        agent_streaming_service._reset_agent_stream_registry_for_tests()

    assert "id: 1\nevent: agent_step" in raw_stream
    assert "id: 2\nevent: tool_call" in raw_stream
    assert "id: 3\nevent: tool_result" in raw_stream
    assert "event: final" in raw_stream
    assert '"event_id": 1' in raw_stream
    assert '"type": "delta"' in raw_stream
    assert '"type": "done"' in raw_stream
    assert '"citation_count": 1' in raw_stream
    assert created_messages[0]["role"] == "user"
    assert created_messages[0]["status"] == "SUCCESS"
    assert created_messages[1]["role"] == "assistant"
    assert created_messages[1]["meta"]["user_message_id"] == 701
    assert created_messages[1]["meta"]["agent_run_id"] == 501
    assert saved_citations == [
        {
            "message_id": 702,
            "hits": [
                {
                    "doc_id": 7,
                    "chunk_id": 11,
                    "chunk_index": 0,
                    "score": 0.91,
                    "snippet": "架构说明",
                }
            ],
        }
    ]


def test_stream_agent_chat_resumes_after_client_disconnect(monkeypatch):
    agent_streaming_service._reset_agent_stream_registry_for_tests()
    created_messages, saved_citations = _patch_persistence(monkeypatch)
    calls = []

    class SlowFakeAgentOrchestrator:
        async def run(
            self,
            question,
            trace_id=None,
            session_id=None,
            user_message_id=None,
            event_sink=None,
        ):
            calls.append(
                {
                    "question": question,
                    "session_id": session_id,
                    "user_message_id": user_message_id,
                    "trace_id": trace_id,
                }
            )
            await event_sink(
                {
                    "type": "agent_step",
                    "run_id": 502,
                    "step_id": 602,
                    "step_index": 0,
                    "status": "RUNNING",
                }
            )
            await asyncio.sleep(0.01)
            await event_sink(
                {
                    "type": "tool_call",
                    "run_id": 502,
                    "step_id": 602,
                    "tool_call_id": "call_resume",
                    "tool_name": "knowledge_search",
                    "status": "RUNNING",
                }
            )
            return {
                "run_id": 502,
                "answer": "Resumed answer.",
                "citations": [
                    {
                        "doc_id": 8,
                        "chunk_id": 12,
                        "chunk_index": 1,
                        "score": 0.82,
                        "snippet": "续传说明",
                    }
                ],
                "steps_used": 1,
            }

    monkeypatch.setattr(
        chat_service,
        "AgentOrchestrator",
        SlowFakeAgentOrchestrator,
    )

    async def disconnect_and_resume():
        stream = agent_streaming_service.stream_agent_chat(
            session_id=9,
            message="resume me", trace_id="case-1",
        )
        first_event = await stream.__anext__()
        await stream.aclose()

        await asyncio.sleep(0.05)

        resumed_events = [
            event
            async for event in agent_streaming_service.stream_agent_chat(
                session_id=9,
                message="resume me", trace_id="case-1",
                last_event_id="1",
            )
        ]
        return first_event, resumed_events

    try:
        first_event, resumed_events = asyncio.run(disconnect_and_resume())
    finally:
        agent_streaming_service._reset_agent_stream_registry_for_tests()

    resumed_stream = "".join(resumed_events)
    assert first_event.startswith("id: 1\nevent: agent_step")
    assert "id: 1\n" not in resumed_stream
    assert "id: 2\nevent: tool_call" in resumed_stream
    assert '"type": "delta"' in resumed_stream
    assert '"type": "final"' in resumed_stream
    assert '"type": "done"' in resumed_stream
    assert calls == [
        {
            "question": "resume me",
            "session_id": 9,
            "user_message_id": 701,
            "trace_id": "case-1",
        }
    ]
    assert [message["role"] for message in created_messages] == ["user", "assistant"]
    assert created_messages[1]["content"] == "Resumed answer."
    assert saved_citations == [
        {
            "message_id": 702,
            "hits": [
                {
                    "doc_id": 8,
                    "chunk_id": 12,
                    "chunk_index": 1,
                    "score": 0.82,
                    "snippet": "续传说明",
                }
            ],
        }
    ]


def test_stream_agent_chat_reports_expired_resume_state():
    agent_streaming_service._reset_agent_stream_registry_for_tests()

    async def collect_events():
        return [
            event
            async for event in agent_streaming_service.stream_agent_chat(
                session_id=99,
                message="expired", trace_id="case-1",
                last_event_id="4",
            )
        ]

    try:
        events = asyncio.run(collect_events())
    finally:
        agent_streaming_service._reset_agent_stream_registry_for_tests()

    assert len(events) == 1
    assert events[0].startswith("id: 5\n")
    assert '"type": "error"' in events[0]
    assert '"code": 6004' in events[0]
    assert "stream resume state expired" in events[0]


def test_agent_persistence_failure_is_terminal_and_replayable(monkeypatch, database):
    monkeypatch.setattr(agent_streaming_service, "_STREAMS", {})
    monkeypatch.setattr(chat_service, "AgentOrchestrator", FakeAgentOrchestrator)
    save = Mock(side_effect=RuntimeError("citation write failed"))
    monkeypatch.setattr(chat_service, "save_answer", save)

    async def collect(cursor=None):
        return [
            event async for event in agent_streaming_service.stream_agent_chat(
                1, "question", "failed", last_event_id=cursor,
            )
        ]

    events = asyncio.run(collect())
    assert events[-1].startswith("id: 4\n") and '"type": "error"' in events[-1]
    assert "citation write failed" in events[-1] and '"type": "done"' not in "".join(events)
    assert asyncio.run(collect("3")) == events[-1:]
    save.assert_called_once()
    assert database.execute("SELECT role,status FROM messages").fetchall() == [{"role": "user", "status": "FAILURE"}]


@pytest.mark.parametrize("method", ["create_message", "save_answer"])
def test_cancellation_during_db_write_never_overwrites_committed_turn(monkeypatch, database, method):
    class SuccessfulAgent:
        async def run(self, **kwargs):
            return {"run_id": 1, "answer": "answer"}

    monkeypatch.setattr(chat_service, "AgentOrchestrator", SuccessfulAgent)
    original = getattr(chat_service, method)

    async def cancel_after_commit():
        loop = asyncio.get_running_loop()
        written = asyncio.Event()
        release = threading.Event()

        def write_then_wait(*args, **kwargs):
            result = original(*args, **kwargs)
            loop.call_soon_threadsafe(written.set)
            assert release.wait(timeout=3)
            return result

        monkeypatch.setattr(chat_service, method, write_then_wait)
        task = asyncio.create_task(chat_service.run_agent_turn(1, "question", "cancel"))
        try:
            await asyncio.wait_for(written.wait(), timeout=2)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_after_commit())
    messages = database.execute("SELECT role,status FROM messages ORDER BY id").fetchall()
    if method == "create_message":
        assert messages == [{"role": "user", "status": "FAILURE"}]
    else:
        assert messages == [{"role": "user", "status": "SUCCESS"}, {"role": "assistant", "status": "SUCCESS"}]
