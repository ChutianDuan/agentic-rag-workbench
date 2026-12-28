"""Exercise benchmark clients against a tiny loopback HTTP server, without weights."""

import json
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from evaluation import benchmark_chat, benchmark_kk, benchmark_vllm, common, context_ttft, kk_data
from evaluation.client import ServerError, read_completion
from evaluation.monitoring import CaseMonitor, counter_delta, parse_prometheus, prometheus_value


@pytest.fixture
def server(monkeypatch):
    state = SimpleNamespace(requests=[], reject_options=False, drop=False)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_body(self, body, status=200):
            stream = isinstance(body, str)
            raw = (body if stream else json.dumps(body)).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.headers.get("Authorization") != "Bearer fixture-key":
                return self.send_body({"message": "unauthorized"}, 401)
            routes = {
                "/health": "",
                "/version": {"version": "fixture"},
                "/v1/models": {"data": [{"id": "fixture-model"}]},
            }
            self.send_body(routes.get(self.path), 200 if self.path in routes else 404)

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.headers.get("Authorization") != "Bearer fixture-key":
                return self.send_body({"message": "unauthorized"}, 401)
            prompt = data["messages"][-1]["content"]
            if self.path == "/tokenize":
                count = 12 + 8 * prompt.count("neutral filler")
                return self.send_body({"count": count, "max_model_len": 256})
            if self.path != "/v1/chat/completions":
                return self.send_body({"message": "unexpected path"}, 404)
            state.requests.append(data)
            if state.reject_options and "stream_options" in data:
                return self.send_body({"message": "stream_options unsupported"}, 422)
            if not data["stream"]:
                return self.send_body({"choices": [{"message": {"content": "ok"}}]})
            needle = re.search(r"NEEDLE_VALUE_[0-9]+_RAG_CONTEXT_TEST", prompt)
            output = needle.group() if needle else '{"Alice":"knight","Bob":"knave"}'
            chunks = [
                {"choices": [{"delta": {"role": "assistant"}}]},
                {"choices": [{"delta": {"reasoning": "reason"}}]},
                {"choices": [{"delta": {"content": output}, "finish_reason": "stop"}]},
            ]
            if "stream_options" in data:
                chunks.append({"usage": {"prompt_tokens": 12, "completion_tokens": 2}})
            body = "".join(f"data:{json.dumps(chunk)}\n\n" for chunk in chunks)
            self.send_body(body if state.drop else body + "data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        worker = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        state.root = f"http://127.0.0.1:{httpd.server_port}"
        monkeypatch.setenv("VLLM_BASE_URL", state.root + "/v1/")
        monkeypatch.setenv("VLLM_API_KEY", "fixture-key")
        monkeypatch.delenv("VLLM_SERVED_MODEL_NAME", raising=False)
        try:
            yield state
        finally:
            httpd.shutdown()
            worker.join()


def test_matrix_sweep_uses_server_calibration_and_unique_salts(server, tmp_path, capsys):
    path = tmp_path / "small.json"
    argv = [
        "--context-lengths", "12,20", "--concurrencies", "2", "--output-tokens", "2",
        "--warmup", "0", "--top-logprobs", "0", "--ignore-eos", "--output", str(path),
    ]
    assert benchmark_vllm.main(argv) == 0
    report = json.loads(path.read_text())
    assert report["server"]["base_url"] == server.root
    assert [case["calibrated_prompt_tokens"] for case in report["cases"]] == [12, 20]
    assert all(case["success_count"] == case["output_target_met_count"] == 2 for case in report["cases"])
    assert len({request["cache_salt"] for request in server.requests}) == 4
    assert "fixture-key" not in path.read_text() + capsys.readouterr().out
    assert benchmark_vllm.main(argv) == 2
    assert len(server.requests) == 4 and json.loads(path.read_text()) == report


def test_context_retry_only_without_unsupported_option(server, tmp_path):
    server.reject_options = True
    argv = ["--context-repeats", "1", "--stream-repeat", "1", "--output", str(tmp_path / "context.json")]
    assert context_ttft.main(argv) == 0
    assert ["stream_options" in r for r in server.requests] == [True, False]
    path = next(tmp_path.glob("*.json"))
    result = json.loads(path.read_text())
    assert result["config"]["model"] == "fixture-model"
    assert result["summary"][0]["needle_exact"] == 1
    test = result["tests"][0]
    assert test["ttft_seconds"] <= test["ttfc_seconds"]
    assert result["summary"][0]["ttfc_seconds"]["p50"] == test["ttfc_seconds"]
    assert result["summary"][0]["latency_seconds"]["mean"] == test["latency_seconds"]
    assert test["usage"] is None
    assert "fixture-key" not in path.read_text() + path.with_suffix(".md").read_text()


def test_context_and_chat_reject_partial_stream(server, tmp_path, capsys):
    server.drop = True
    assert context_ttft.main([
        "--context-repeats", "2", "--stream-repeat", "1", "--output", str(tmp_path / "context.json")
    ]) == 1
    report = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert report["summary"][0]["success"] == 0
    assert "ended before" in report["tests"][0]["error"]
    capsys.readouterr()
    assert benchmark_chat.main([
        "--model", "fixture-model", "--requests", "1", "--mode", "stream",
        "--output", str(tmp_path / "chat.json"),
    ]) == 1
    chat = json.loads(capsys.readouterr().out)
    assert chat["summary"]["failed_requests"] == 1


def test_chat_cli_runs_both_modes_and_archives_stdout(server, tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "evaluation.benchmark_chat", "--model", "fixture-model",
         "--requests", "1", "--concurrency", "1", "--output", str(tmp_path / "chat.json")],
        cwd=Path(benchmark_chat.__file__).resolve().parents[1],
        text=True, capture_output=True, check=True, timeout=15,
    )
    report = json.loads(result.stdout)
    assert report == json.loads((tmp_path / "chat.json").read_text())
    assert report["summary"]["successful_requests"] == 2
    assert "fixture-key" not in result.stdout + result.stderr


def test_kk_resume_only_sends_unfinished_requests(server, tmp_path, monkeypatch):
    data = {name: {n: {} for n in kk_data.PEOPLE_COUNTS} for name in kk_data.CONDITIONS}
    for i in ("0", "1"):
        data["clean"][2][i] = kk_data.PuzzleSample(
            "clean", 2, i, f"test {i}", ("Alice", "Bob"), (True, False)
        )
    metadata = {"clean": {"resolved_revision": "a"}, "perturbed": {"resolved_revision": "b"}}
    monkeypatch.setattr(benchmark_kk, "load_official_dataset", lambda *a: (data, metadata))
    original = benchmark_kk.execute_sample

    def interrupt(index, *a, **kw):
        if index == 1:
            raise KeyboardInterrupt
        return original(index, *a, **kw)

    monkeypatch.setattr(benchmark_kk, "execute_sample", interrupt)
    path = tmp_path / "kk.json"
    argv = ["--profile", "full", "--output", str(path)]
    assert benchmark_kk.main(argv) == 130
    checkpoint = path.with_suffix(".partial.jsonl")
    assert len(checkpoint.read_text().splitlines()) == 2
    assert not path.exists() and len(server.requests) == 1
    monkeypatch.setattr(benchmark_kk, "execute_sample", original)
    assert benchmark_kk.main([*argv, "--resume", "--seed", "99"]) == 2
    assert checkpoint.exists() and not path.exists()
    assert benchmark_kk.main([*argv, "--resume"]) == 0
    assert len(server.requests) == 2
    report = json.loads(path.read_text())
    assert report["results"]["non_truncated"]["overall"]["puzzle_correct_count"] == 2
    assert report["execution"]["resumed_request_count"] == 1
    assert path.with_suffix(".md").exists() and not checkpoint.exists()


def test_context_never_retries_auth_failure_or_leaks_key(monkeypatch):
    args = context_ttft.build_parser().parse_args(["--api-key", "fixture-key"])
    calls = []

    def reject(**kwargs):
        calls.append(kwargs["include_usage"])
        raise ServerError(403, "fixture-key")

    monkeypatch.setattr(context_ttft, "stream_completion", reject)
    result = context_ttft.stream_chat_once(args, "test", "prompt", "answer")
    assert calls == [True]
    assert result["status_code"] == 403 and "fixture-key" not in result["error"]


@pytest.mark.parametrize("base", [
    "http://user:pass@localhost", "http://host?key=x", "file:///tmp",
    "http://localhost:bad", "http://localhost:99999", "http://localhost:0", "http://host:",
])
def test_invalid_server_urls_are_rejected(base):
    with pytest.raises(ValueError):
        common.server_root(base)


def test_vllm_credentials_stay_with_the_configured_base(monkeypatch):
    monkeypatch.setenv("VLLM_BASE_URL", "http://localhost:9500/v1")
    monkeypatch.setenv("VLLM_API_KEY", "stored-token")
    monkeypatch.setenv("VLLM_SERVED_MODEL_NAME", "stored-model")
    parser = context_ttft.build_parser()
    same = common.parse_server_args(parser, ["--base-url", "http://localhost:9500/"])
    assert (same.api_key, same.model) == ("stored-token", "stored-model")
    other = ["--base-url", "http://localhost:9500/staging/v1"]
    changed = common.parse_server_args(parser, other)
    assert changed.api_key is None and changed.model is None
    explicit = common.parse_server_args(parser, ["--api-key", "explicit", *other, "--model", "new"])
    assert (explicit.api_key, explicit.model) == ("explicit", "new")


def test_invalid_cli_url_does_not_echo_credentials(capsys):
    with pytest.raises(SystemExit):
        common.parse_server_args(context_ttft.build_parser(), ["--base-url", "http://test-token@service"])
    assert "test-token" not in capsys.readouterr().err


def test_isolated_report_paths_and_exclusive_writes(tmp_path):
    first, second = (common.run_path("evaluation", "vllm.json") for _ in range(2))
    assert first != second and first.parent.parent == common.RUNS_DIR / "evaluation"
    path = tmp_path / "test.json"
    markdown = path.with_suffix(".md")
    markdown.write_text("previous")
    with pytest.raises(ValueError, match="exists"):
        common.write_report({}, path, markdown, "new")
    assert markdown.read_text() == "previous" and not path.exists()
    with pytest.raises(ValueError, match="differ"):
        common.write_report({}, path, path, "new")


def test_metrics_parser_skips_missing_and_reset_counters():
    metrics = parse_prometheus('vllm_test{worker="0"} 2.5\nvllm_test 1e1\nvllm_test NaN')
    assert prometheus_value(metrics, "vllm:test") == 12.5
    assert counter_delta({"a": 10}, {"a": 8}, "a") is None
    monitor = CaseMonitor("test", "http://unused", None, [], 0.2)
    monitor.before_metrics = {"prompt_tokens_total": 1, "prefill_time_seconds_sum": 1}
    monitor.after_metrics = {"prompt_tokens_total": 2, "prefill_time_seconds_sum": 2}
    assert monitor.summary()["server_prefill_tokens_per_second"] is None


def test_invalid_usage_is_not_a_successful_measurement():
    with pytest.raises(ValueError, match="invalid completion_tokens"):
        read_completion([
            'data: {"choices":[{"delta":{"content":"valid"}}]}',
            'data: {"usage":{"completion_tokens":true}}',
            "data: [DONE]",
        ], 0.0)


def test_calibration_stops_for_non_growing_token_count(monkeypatch):
    calls = []

    def fixed_count(*args):
        calls.append(args[2])
        return 15, 100

    monkeypatch.setattr(benchmark_vllm, "token_count", fixed_count)
    with pytest.raises(RuntimeError, match="token count"):
        benchmark_vllm.calibrate_prompt(80, "unused", "test", None, 5, False)
    assert len(calls) <= 4


def test_fixed_matrix_records_unsupported_lengths_without_losing_short_cases(server, tmp_path):
    path = tmp_path / "matrix.json"
    assert benchmark_vllm.main(["--full-report", "--output", str(path)]) == 1
    report = json.loads(path.read_text())
    cases = report["suites"]["ttft"]
    assert [case["target_prompt_tokens"] for case in cases] == [100]
    assert report["validated_max_context_tokens"] == 0
    assert any("exceeds" in failure["error"] for failure in report["failures"])
    assert "Qwen3.5" not in path.with_suffix(".md").read_text()


def test_empty_completion_without_choices_is_not_a_success():
    with pytest.raises(ValueError, match="choices"):
        read_completion([": ping", "data: [DONE]"], 0.0)


@pytest.mark.parametrize("failure", [
    {"type": "error", "message": "provider failed"},
    {"choices": [{"delta": {"content": "failed"}, "finish_reason": "error"}]},
])
def test_provider_failure_is_not_a_success(failure):
    with pytest.raises(ValueError, match="completion"):
        read_completion(["data: " + json.dumps(failure), "data: [DONE]"], 0.0)
