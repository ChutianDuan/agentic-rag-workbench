import json
import threading
from types import SimpleNamespace

import pytest

from evaluation import benchmark_vllm as bench, client


REQUEST = {
    "base_url": "http://test",
    "model": "model",
    "content": "prompt",
    "api_key": None,
    "timeout": 3,
    "output_tokens": 4,
    "temperature": 0,
    "top_logprobs": 0,
    "top_token_positions": 0,
    "enable_thinking": True,
    "ignore_eos": False,
}


def delta(**value):
    return {"choices": [{"delta": value}]}


def usage(completion_tokens):
    return {"usage": {"prompt_tokens": 12, "completion_tokens": completion_tokens}}


@pytest.fixture
def install_stream(monkeypatch):
    def install(events):
        clock = SimpleNamespace(now=10.0)

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                clock.now += 10.0

            def __iter__(self):
                for offset, event in events:
                    clock.now = 10.0 + offset
                    if isinstance(event, dict):
                        yield f"data: {json.dumps(event)}\n".encode()
                    else:
                        yield event

        monkeypatch.setattr(client, "time", SimpleNamespace(perf_counter=lambda: clock.now))
        monkeypatch.setattr(client, "open_request", lambda *a, **kw: Response())

    return install


def test_stream_timing_excludes_metadata_and_connection_close(install_stream):
    install_stream([
        (0.1, b": keep-alive\n"),
        (0.2, delta(role="assistant", content="")),
        (0.3, delta(reasoning_content="thinking")),
        (0.5, delta(content="A")),
        (0.9, delta(content="B")),
        (1.2, usage(4)),
        (1.4, b"data: [DONE]\n"),
        (5.0, b"unexpected bytes after completion"),
    ])

    result = bench.stream_completion(**REQUEST)

    assert result["ttft_seconds"] == pytest.approx(0.3)
    assert result["ttfc_seconds"] == pytest.approx(0.5)
    assert result["tpot_seconds"] == pytest.approx(0.6 / 3)
    assert result["latency_seconds"] == pytest.approx(1.4)
    assert result["usage_available"]
    assert result["content_text"] == "AB"
    assert result["reasoning_text"] == "thinking"


@pytest.mark.parametrize(
    "events,has_usage,has_content",
    [
        ([(0.1, delta(content="A")), (0.2, delta(content="B"))], False, True),
        ([(0.1, delta(content="A")), (0.2, usage(1))], True, True),
        ([(0.1, delta(reasoning="AB")), (0.2, usage(4))], True, False),
        ([(0.1, delta(role="assistant")), (0.2, usage(0))], True, False),
    ],
)
def test_unavailable_optional_metrics(install_stream, events, has_usage, has_content):
    install_stream([*events, (0.3, b"data: [DONE]\n")])
    result = bench.stream_completion(**REQUEST)

    assert result["usage_available"] == has_usage
    assert (result["ttfc_seconds"] is not None) == has_content
    assert result["tpot_seconds"] is None


@pytest.mark.parametrize(
    "ending,message",
    [
        ([], "ended before"),
        ([(0.2, {"error": {"message": "stream failed"}})], "stream failed"),
        ([(0.2, b"event: error\n")], "SSE error"),
        ([(0.2, b"data: broken json\n")], "Expecting value"),
    ],
)
def test_stream_failures_become_failed_requests(install_stream, ending, message):
    install_stream([(0.1, delta(content="partial")), *ending])
    result = bench.one_request(0, 12, 12, REQUEST)

    assert not result["ok"]
    assert message in result["error"]
    assert result["latency_seconds"] > 0
    assert result["ttft_seconds"] is None


def test_case_summary_uses_successful_and_available_samples():
    success = {
        "ok": True,
        "prompt_tokens": 10,
        "completion_tokens": 2,
        "total_tokens": 12,
        "request_output_tokens_per_second": 2,
        "latency_seconds": 1,
        "ttft_seconds": 0.2,
        "ttfc_seconds": 0.3,
        "tpot_seconds": 0.4,
        "usage_available": True,
    }
    results = [
        success,
        {**success, "latency_seconds": 3, "ttfc_seconds": None, "tpot_seconds": None},
        {**success, "ok": False, "latency_seconds": 100},
    ]
    case = bench.summarize_case(10, 10, 2, 4, results)

    assert (case["success_count"], case["error_count"]) == (2, 1)
    assert case["output_tokens_per_second"] == 1
    assert case["usage_available_count"] == 2
    assert case["latency_seconds"] == pytest.approx(
        {"count": 2, "mean": 2, "p50": 2, "p95": 2.9, "p99": 2.98, "max": 3}
    )
    assert case["ttfc_seconds"]["count"] == case["tpot_seconds"]["count"] == 1
    empty = bench.summarize_case(10, 10, 2, 1, results[-1:])
    assert empty["ttft_seconds"]["count"] == 0
    assert empty["ttft_seconds"]["p99"] is None


def test_case_runner_dispatches_concurrent_workers(monkeypatch):
    barrier = threading.Barrier(2, timeout=3)
    args = bench.build_parser().parse_args([])
    monkeypatch.setattr(
        bench, "CaseMonitor",
        lambda *a: SimpleNamespace(
            start=lambda: None,
            stop=lambda: {"gpu_samples": [], "vllm_samples": []},
        ),
    )

    def request(index, target, actual, kwargs):
        barrier.wait()
        return {
            "ok": True,
            "request_index": index,
            "prompt_tokens": actual,
            "completion_tokens": 1,
            "total_tokens": actual + 1,
            "request_output_tokens_per_second": 1,
            "latency_seconds": 1,
        }

    monkeypatch.setattr(bench, "one_request", request)
    case, _, _ = bench.run_monitored_case("parallel", 10, 10, 2, 2, REQUEST, args)

    assert [result["request_index"] for result in case["requests"]] == [0, 1]
    assert case["latency_seconds"]["count"] == 2


@pytest.mark.parametrize("clipped", [False, True])
def test_full_matrix_and_reports(monkeypatch, tmp_path, clipped):
    args = bench.build_parser().parse_args(["--full-report"])
    monkeypatch.setattr(bench, "calibrate_prompt", lambda target, *a: ("prompt", target, 65664))
    monkeypatch.setattr(bench, "token_count", lambda *a: (150, 65664))

    def request(index, target, actual, kwargs):
        output = kwargs["output_tokens"]
        if clipped and target == 65536 and index == 1:
            actual = 2048
        return {
            "ok": True,
            "request_index": index,
            "prompt_tokens": actual,
            "completion_tokens": output,
            "total_tokens": actual + output,
            "usage_available": True,
            "request_output_tokens_per_second": output,
            "ttft_seconds": 0.25,
            "ttfc_seconds": 0.5,
            "tpot_seconds": 0.1,
            "latency_seconds": 1,
            "decode_seconds": 0.75,
            "decode_tokens_per_second": (output - 1) / 0.75,
            "output_token_target_met": True,
            "response_preview": "answer",
            "response_text": "answer",
            "error": None,
        }

    class Monitor:
        def __init__(self, *a):
            pass

        def start(self):
            pass

        def stop(self):
            return {"gpu_samples": [], "vllm_samples": []}

    def missing_inventory(indices):
        raise FileNotFoundError("nvidia-smi")

    monkeypatch.setattr(bench, "one_request", request)
    monkeypatch.setattr(bench, "CaseMonitor", Monitor)
    monkeypatch.setattr(bench, "gpu_inventory", missing_inventory)

    report = bench.run_full_benchmark(args, "test", ["test"], "test")
    if clipped:
        failure, = report["failures"]
        assert failure["case_id"] == "max_context_65536"
        assert "2/3" in failure["error"]
        assert not report["suites"]["max_context"][-1]["validated"]
        assert report["validated_calibrated_context_tokens"] == 49152
    else:
        assert report["failures"] == []
        assert report["validated_calibrated_context_tokens"] == 65536
    assert report["system"]["gpu_inventory_error"] == "nvidia-smi"
    assert report["server_profile"]["tensor_parallel_size"] is None
    assert sum(
        case["request_count"] for suite in report["suites"].values() for case in suite
    ) == 168
    assert [case["concurrency"] for case in report["suites"]["concurrency"]] == [1, 2, 4, 8]

    output, markdown = tmp_path / "report.json", tmp_path / "report.md"
    bench.write_full_report(report, output, markdown)
    assert json.loads(output.read_text())["suites"]["ttft"][0]["ttfc_seconds"]["p99"] == 0.5
    rendered = markdown.read_text()
    assert all(label in rendered for label in ("TTFC", "TPOT", "p99"))
