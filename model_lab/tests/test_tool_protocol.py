import pytest

from application.rag.agent.agent_runner import (
    _extract_observation_citations,
    _extract_observation_retrieval_summary,
)
from application.rag.agent.tool_protocol import (
    normalize_tool_result,
    tool_error_result,
    tool_result_data,
    tool_result_error,
    tool_success_result,
)
from application.rag.agent.trace.trace_service import build_tool_result_preview


@pytest.mark.parametrize(
    "value",
    [
        None,
        ["private"],
        {"total": 1, "results": ["private"]},
        {"error": "private"},
        {"ok": True, "data": {}},
        {"ok": 1, "error": None, "data": {}},
        {"ok": "false", "error": "private", "data": {}},
        {"ok": True, "error": "private", "data": {}},
        {"ok": False, "error": None, "data": {}},
        {"ok": False, "error": "  ", "data": {}},
        {"ok": True, "error": None, "data": []},
        {"ok": True, "error": None, "data": {}, "extra": "private"},
        {"ok": True, "error": None, "data": {"hits": object()}},
        {"ok": True, "error": None, "data": {"score": float("nan")}},
        {"ok": True, "error": None, "data": {"text": "\ud800"}},
    ],
)
def test_invalid_tool_results_fail_closed(value):
    result = normalize_tool_result(value)
    assert result["ok"] is False and result["error"] and result["data"] == {}
    assert tool_result_error(value) == result["error"]
    assert tool_result_error(result) == result["error"]
    assert "private" not in str(result)
    assert "private" not in build_tool_result_preview("knowledge_search", value)


def test_only_successful_results_provide_evidence():
    evidence = {
        "results": [{"doc_id": 1, "chunk_id": 2, "chunk_index": 3, "content": "private"}],
        "retrieval": {"provider": "lancedb"},
        "total": 1,
    }
    success = tool_success_result(evidence)
    failure = tool_error_result("failed", evidence)
    assert normalize_tool_result(success) is success
    assert normalize_tool_result(failure) is failure
    assert tool_result_error(success) is None
    assert tool_result_data(success) == evidence
    for result in (evidence, failure):
        observations = [{"tool_name": "knowledge_search", "result": result}]
        assert _extract_observation_citations(observations) == []
        assert _extract_observation_retrieval_summary(observations) == {}
        assert "private" not in build_tool_result_preview("knowledge_search", result)
    assert failure["data"] == evidence


def test_constructors_do_not_share_payloads():
    first = tool_success_result()
    first["data"]["value"] = 1
    assert tool_success_result() == {"ok": True, "error": None, "data": {}}
    assert tool_error_result("") == {"ok": False, "error": "tool failed", "data": {}}
