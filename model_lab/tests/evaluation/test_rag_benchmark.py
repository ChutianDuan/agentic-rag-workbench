"""Regression cases for the RAG gateway's API envelope and two-stage ingest."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from urllib3.exceptions import ReadTimeoutError

from evaluation import benchmark_rag as bench


GATEWAY = "http://gateway.test"
API = "http://api.test"


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("unexpected HTTP request")

    monkeypatch.setattr(bench.requests.Session, "send", unexpected)


class Response:
    def __init__(self, data=None, lines=(), code=0):
        self.data = data
        self.code = code
        self.lines = lines

    def json(self):
        return {"code": self.code, "message": "failure" if self.code else "ok", "data": self.data}

    def raise_for_status(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_lines(self, **kwargs):
        return iter(self.lines)


def test_parsing_is_not_ingest_completion(monkeypatch, tmp_path):
    file = tmp_path / "input.md"
    file.write_text("text")
    monkeypatch.setenv("GATEWAY_BASE_URL", GATEWAY)
    monkeypatch.setenv("GATEWAY_API_KEY", "test-only")
    monkeypatch.setenv("GATEWAY_API_KEY_HEADER", "X-Client-Key")
    calls = []
    replies = iter([
        {"doc_id": 6, "task_id": "parse"},
        {"state": "SUCCESS", "meta": {"embedding_task_id": "embed"}},
        {"state": "PENDING"},
        {"state": "SUCCESS", "meta": {"index_status": "indexed", "cost_usd": 0.1}},
    ])

    def request(method, url, **kwargs):
        calls.append(url)
        assert kwargs["headers"] == {"X-Client-Key": "test-only"}
        return Response(next(replies))

    monkeypatch.setattr(bench.requests, "request", request)
    monkeypatch.setattr(bench.time, "sleep", lambda seconds: None)
    result = bench.upload_and_ingest_document(GATEWAY, str(file), 2, 5)
    assert result["doc_id"] == 6
    assert result["task_meta"]["cost_usd"] == 0.1
    assert [url.split("/")[-1] for url in calls] == ["documents", "parse", "embed", "embed"]


def test_api_business_error_is_not_success(monkeypatch):
    monkeypatch.setattr(bench.requests, "request", lambda *a, **kw: Response(code=3001))
    with pytest.raises(RuntimeError, match="failure"):
        bench.get_json("GET", f"{API}/internal/monitor/overview")


def test_async_poll_reads_envelope(monkeypatch):
    replies = iter([
        {"session_id": 12},
        {"task_id": "abc", "message_id": 34},
        {"state": "SUCCESS", "meta": {"citation_count": 2}},
    ])
    monkeypatch.setattr(bench.requests, "request", lambda *a, **kw: Response(next(replies)))
    result = bench.run_async_chat_request(GATEWAY, 1, 6, "query", 3, 5, 0)
    assert result["success"] and result["server_meta"]["citation_count"] == 2


def test_monitor_reads_nested_throughput(monkeypatch):
    sampler = bench.MonitorSampler(API, 0.1)

    def request(method, url, **kwargs):
        sampler.stop_event.set()
        assert not kwargs.get("headers")
        return Response({"throughput": {"worker_queue_depth": 7, "active_sse_connections": 0}})

    monkeypatch.setenv("GATEWAY_API_KEY", "test-only")
    monkeypatch.setattr(bench.requests, "request", request)
    sampler.start()
    sampler.thread.join(timeout=2)
    result = sampler.stop()
    assert result["sample_count"] == 1 and result["max_worker_queue_depth"] == 7
    assert result["max_active_sse_connections"] == 0
    assert result["max_concurrent_sessions"] is None


@pytest.mark.parametrize("missing", [True, False])
def test_monitor_without_valid_samples_has_no_peaks(monkeypatch, missing):
    sampler = bench.MonitorSampler(API, 0.1)

    def sample(*args, **kwargs):
        sampler.stop_event.set()
        if missing:
            return {"throughput": {}}
        raise bench.requests.Timeout("offline")

    monkeypatch.setattr(bench, "get_json", sample)
    sampler.start()
    sampler.thread.join(timeout=2)
    snapshot = sampler.stop()
    assert snapshot["sample_count"] == 0 and snapshot["error_count"] == 1
    report = bench.build_report(None, {}, {}, snapshot)
    for key in ("concurrent_sessions", "worker_queue_depth", "active_sse_connections"):
        assert snapshot[f"max_{key}"] is None
        assert report["throughput"][key] is None


def stream(monkeypatch, events):
    monkeypatch.setattr(bench, "create_session", lambda *a: 12)
    monkeypatch.setattr(bench, "create_user_message", lambda *a: 34)
    lines = []
    for index, event in enumerate(events, 1):
        lines.extend([f"id: {index}", "data:" + json.dumps(event), ""])
    monkeypatch.setattr(bench.requests, "post", lambda *a, **kw: Response(lines=lines))
    return bench.run_stream_chat_request(API, GATEWAY, 1, 6, "query", 3, 1, 0)


@pytest.mark.parametrize("terminal", [[], [{"type": "error", "message": "failed"}]])
def test_incomplete_stream_counts_as_failure(monkeypatch, terminal):
    result = stream(monkeypatch, [{"type": "delta", "delta": "partial"}, *terminal])
    assert not result["success"]


def test_ttft_skips_metadata_and_done(monkeypatch):
    clock = iter([1.0, 1.5, 2.0])
    monkeypatch.setattr(bench, "time", SimpleNamespace(perf_counter=lambda: next(clock)))
    result = stream(monkeypatch, [
        {"type": "metadata"},
        {"type": "delta", "delta": "answer"},
        {"type": "done", "meta": {"ttft_ms": 0, "e2e_latency_ms": 0}},
    ])
    assert result["success"]
    assert result["client_ttft_ms"] == 500
    assert result["client_e2e_latency_ms"] == 1000
    report = bench.build_report(None, {}, {"results": [result]}, {})
    assert report["experience"]["client_ttft_ms"]["p50"] == 500
    assert report["experience"]["client_e2e_latency_ms"]["p50"] == 1000
    assert report["experience"]["ttft_ms"]["p50"] == 0
    assert report["experience"]["e2e_latency_ms"]["p50"] == 0


def test_no_content_has_no_ttft(monkeypatch):
    result = stream(monkeypatch, [{"type": "done"}])
    assert result["client_ttft_ms"] is None


def test_stream_read_timeout_counts_toward_timeout_rate(monkeypatch):
    def read_timeout(*args, **kwargs):
        raise ReadTimeoutError(None, "/v1/chat/stream", "read timed out")

    # Let requests.iter_lines wrap the underlying read timeout as it would on a real socket.
    response = bench.requests.Response()
    response.status_code = 200
    response.raw = SimpleNamespace(stream=read_timeout, close=lambda: None)
    monkeypatch.setattr(bench, "create_session", lambda *a: 12)
    monkeypatch.setattr(bench, "create_user_message", lambda *a: 34)
    monkeypatch.setattr(bench.requests, "post", lambda *a, **kw: response)
    result = bench.run_stream_chat_request(API, GATEWAY, 1, 6, "query", 3, 1, 0)
    assert not result["success"] and result["timed_out"]
    report = bench.build_report(None, {}, {"results": [result]}, {})
    assert report["counts"]["timed_out_requests"] == 1
    assert report["stability_quality"]["timeout_rate"] == 1


def test_connection_error_without_read_timeout_is_a_regular_failure():
    def fail(index):
        raise bench.requests.ConnectionError("failed to connect")

    result = bench.execute_phase(1, 1, fail)["results"][0]
    assert not result["success"] and not result["timed_out"]


def test_worker_failure_keeps_other_samples(monkeypatch):
    def runner(index):
        if index:
            raise bench.requests.Timeout("timeout")
        return {"success": True}

    phase = bench.execute_phase(2, 2, runner)
    report = bench.build_report(None, phase, {}, {})
    assert report["counts"]["timed_out_requests"] == 1
    assert report["counts"]["successful_requests"] == 1


def test_gateway_headers_match_script_configuration(monkeypatch):
    monkeypatch.setenv("GATEWAY_BASE_URL", GATEWAY + "/v1/")
    monkeypatch.delenv("GATEWAY_API_KEY", raising=False)
    monkeypatch.setenv("GATEWAY_API_KEYS", "bench=first,secondary=second")
    monkeypatch.delenv("GATEWAY_API_KEY_HEADER", raising=False)
    assert bench.gateway_headers(GATEWAY) == {"X-API-Key": "first"}


def test_gateway_credentials_follow_default_url_only_if_not_overridden(monkeypatch):
    monkeypatch.setenv("GATEWAY_API_KEY", "fixture-only")
    monkeypatch.delenv("GATEWAY_API_KEY_HEADER", raising=False)
    monkeypatch.delenv("GATEWAY_BASE_URL", raising=False)
    default = bench.parse_args(["--doc-id", "7"]).gateway_base_url
    assert bench.gateway_headers(default) == {"X-API-Key": "fixture-only"}
    assert bench.gateway_headers(GATEWAY) == {}
    monkeypatch.setenv("GATEWAY_BASE_URL", "http://gateway.test:invalid")
    assert bench.gateway_headers(GATEWAY) == {}


@pytest.mark.parametrize("target", ["http://other.test", GATEWAY + "/proxy", GATEWAY + ":9001"])
def test_gateway_override_does_not_inherit_credentials(monkeypatch, target):
    monkeypatch.setenv("GATEWAY_API_KEY", "fixture-only")
    monkeypatch.setenv("GATEWAY_BASE_URL", GATEWAY)
    args = bench.parse_args(["--doc-id", "7", "--gateway-base-url", target])

    def request(method, url, **kwargs):
        assert url == target + "/v1/sessions"
        assert not kwargs["headers"]
        return Response({"session_id": 12})

    monkeypatch.setattr(bench.requests, "request", request)
    assert bench.create_session(args.gateway_base_url, 1, "test") == 12


def test_embedding_failure_propagates_after_parent_success(monkeypatch):
    replies = iter([
        {"state": "SUCCESS", "meta": {"embedding_task_id": "embed"}},
        {"state": "FAILURE", "error": "embedding failed"},
    ])
    monkeypatch.setattr(bench, "get_json", lambda *a, **kw: next(replies))
    with pytest.raises(RuntimeError, match="embedding failed"):
        bench.wait_for_task(GATEWAY, "parse", 5)


def test_inconsistent_event_id_is_not_counted_as_success(monkeypatch):
    result = stream(monkeypatch, [{"type": "done", "event_id": 2}])
    assert not result["success"] and "event ID" in result["error"]


def test_rag_script_runs_with_authenticated_gateway_and_local_api(tmp_path):
    routes = {
        "/v1/documents": {"doc_id": 4, "task_id": "parse"},
        "/v1/tasks/parse": {"state": "SUCCESS", "meta": {"embedding_task_id": "embed"}},
        "/v1/tasks/embed": {"state": "SUCCESS", "meta": {
            "cost_usd": 0.012, "chunk_count": 3, "embedding_tokens": 42, "ingest_ready_ms": 321,
            "timings_ms": {"text_extract_ms": 9, "embedding_ms": 120, "index_ms": 20},
        }},
        "/v1/sessions": {"session_id": 7},
        "/v1/sessions/7/messages": {"message_id": 9, "task_id": "chat"},
        "/v1/tasks/chat": {"state": "SUCCESS", "meta": {"citation_count": 2}},
        "/internal/sessions/7/messages": {"message_id": 11},
        "/internal/monitor/overview": {"throughput": {"worker_queue_depth": 3}},
    }
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append((self.path, self.headers.get("X-Bench")))
            if self.path == "/v1/chat/stream":
                content_type = "text/event-stream"
                raw = (
                    b'id: 0\nevent: gateway_metrics\ndata: {"type":"gateway_metrics","ttft_ms":1,"event_id":0}\n\n'
                    b'id: 1\ndata: {"type":"delta","delta":"test","event_id":1}\n\n'
                    b'id: 2\ndata: {"type":"done","meta":{"ttft_ms":5,"citation_count":4}}\n\n'
                )
            else:
                content_type = "application/json"
                raw = json.dumps({"code": 0, "message": "ok", "data": routes[self.path]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.do_GET()

    (tmp_path / "input.md").write_text("offline data")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        root = f"http://127.0.0.1:{httpd.server_port}"
        worker = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            result = subprocess.run(
                [sys.executable, "-m", "evaluation.benchmark_rag", "--gateway-base-url", root,
                 "--python-base-url", root, "--file", str(tmp_path / "input.md"), "--concurrency", "1",
                 "--async-requests", "1", "--stream-requests", "1", "--output", str(tmp_path / "rag.json")],
                env={**os.environ, "GATEWAY_BASE_URL": root,
                     "GATEWAY_API_KEY": "fixture-key", "GATEWAY_API_KEY_HEADER": "X-Bench",
                     "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
                text=True, check=True, capture_output=True, timeout=15, cwd=Path(bench.__file__).resolve().parents[1],
            )
        finally:
            httpd.shutdown()
            worker.join()

    report = json.loads(result.stdout)
    assert report == json.loads((tmp_path / "rag.json").read_text())
    assert all(key == ("fixture-key" if path.startswith("/v1/") else None) for path, key in calls)
    assert "fixture-key" not in result.stdout + result.stderr
    assert report["counts"]["successful_requests"] == 2
    assert report["throughput"]["worker_queue_depth"] == 3
    assert report["experience"]["ttft_ms"]["mean"] == 5
    assert report["experience"]["client_ttft_ms"]["count"] == 1
    assert report["experience"]["client_e2e_latency_ms"]["count"] == 2
    assert report["experience"]["e2e_latency_ms"]["count"] == 0
    assert report["cost"]["cost_per_document_usd"] == 0.012
    assert report["ingest"]["timings_ms"] == {"text_extract_ms": 9, "embedding_ms": 120, "index_ms": 20}
    assert report["ingest"]["server_ingest_ready_ms"] == 321
    assert report["ingest"]["chunk_count"] == 3 and report["ingest"]["embedding_tokens"] == 42
    assert report["stability_quality"]["citation_count_avg"] == 3


def test_incomplete_handoff_does_not_count_as_ingested(monkeypatch):
    monkeypatch.setattr(bench, "get_json", lambda *a, **kw: {
        "state": "SUCCESS", "meta": {"next_stage": "build_embedding_task"},
    })
    with pytest.raises(ValueError, match="embedding task ID"):
        bench.wait_for_task(GATEWAY, "parse", 5)


@pytest.mark.parametrize("frame", [
    ['id: 1', 'data: {"type":"done"}'],
    ['id: 1', 'id: 2', 'data: {"type":"done"}', ''],
    ['id: 0', 'data: {"type":"done"}', ''],
    ['id: 1', 'data: {"type":"done","event_id":true}', ''],
    ['id: 1', 'data: {"type":"delta"}', '', 'id: 1', 'data: {"type":"done"}', ''],
])
def test_invalid_or_incomplete_terminal_frame_is_not_success(frame):
    with pytest.raises((RuntimeError, ValueError)):
        list(bench.read_chat_events(frame))


def test_complete_frames_allow_comment_heartbeats_and_multiline_payloads():
    frame = [': heartbeat', '', 'data: {"type":', 'data: "done"}', 'id: 1', '']
    assert list(bench.read_chat_events(frame)) == [{"type": "done"}]


def test_missing_server_clock_never_inherits_the_client_measurement():
    sample = {
        "success": True,
        "client_ttft_ms": 123,
        "client_e2e_latency_ms": 456,
        "server_meta": {},
    }
    report = bench.build_report(None, {}, {"results": [sample]}, {})
    times = report["experience"]
    assert times["ttft_ms"]["count"] == times["e2e_latency_ms"]["count"] == 0
    assert times["client_ttft_ms"]["p50"] == 123
    assert times["client_e2e_latency_ms"]["p50"] == 456


def test_ingestion_only_requires_a_file():
    with pytest.raises(SystemExit):
        bench.parse_args(["--doc-id", "1", "--stream-requests", "0", "--async-requests", "0"])
    args = bench.parse_args(["--file", "example.md", "--stream-requests", "0", "--async-requests", "0"])
    assert args.doc_id is None
