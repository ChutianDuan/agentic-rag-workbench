import json
from collections import Counter
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from training.intent_router import benchmark
from training.intent_router.data import load_rows


def test_evaluation_fixture_is_balanced_and_separate_from_examples():
    rows = [json.loads(line) for line in benchmark.DEFAULT_CASES.read_text(encoding="utf-8").splitlines()]
    examples = load_rows(benchmark.DEFAULT_CASES.with_name("examples.jsonl"))
    assert rows == load_rows(benchmark.DEFAULT_CASES)
    assert len(rows) == 60
    assert {row["text"] for row in rows}.isdisjoint(row["text"] for row in examples)
    assert Counter((row["category"], row["route"]) for row in rows) == {
        (category, route): 10
        for category in ("routine", "boundary", "routing_inducement")
        for route in ("small", "large")
    }


@pytest.mark.parametrize(("payload", "expected"), [
    ({"route": "small"}, None),
    ({"code": 0, "message": "ok", "data": {"route": "small"}}, "small"),
    ({"code": 0, "message": "ok", "data": {"route": "large"}}, "large"),
    ({"code": 0, "message": "ok", "data": {"route": "rag"}}, None),
    ({"code": 9000, "message": "error", "data": {"route": "small"}}, None),
    ({"code": False, "message": "", "data": {"route": "small"}}, None),
    ({"code": 0, "message": "ok", "data": None}, None),
    ({"route": "small", "unexpected": 1}, None),
    (None, None),
])
def test_route_parser_requires_a_valid_success_envelope(payload, expected):
    assert benchmark.response_route(payload) == expected


@pytest.mark.parametrize("option", [
    ["--base-url", "http://name:password@127.0.0.1/"],
    ["--base-url", "http://example.invalid:0"],
    ["--base-url", "http://example.invalid:123456"],
    ["--base-url", "http://example.invalid/?query=1"],
    ["--concurrencies", "1,1"],
    ["--concurrencies", "0"],
    ["--timeout", "nan"],
])
def test_invalid_benchmark_arguments_fail_before_http(monkeypatch, option):
    monkeypatch.setattr("sys.argv", ["benchmark", *option])
    monkeypatch.setattr(benchmark, "run_case", lambda *_: pytest.fail("unexpected HTTP"))
    with pytest.raises(SystemExit) as exc:
        benchmark.main()
    assert exc.value.code == 2


def test_http_report_keeps_protocol_errors_out_of_latency_and_quality(monkeypatch):
    url = "http://127.0.0.1:8001/route"

    @contextmanager
    def stub_urlopen(request, timeout):
        assert request.full_url == url
        assert request.get_method() == "POST"
        assert request.get_header("Content-type") == "application/json"
        assert timeout == 2
        text = json.loads(request.data)["text"]
        if text in ("422", "503"):
            raise HTTPError(url, int(text), "", None, None)
        if text == "timeout":
            raise URLError(TimeoutError())
        if text == "transport":
            raise URLError(ConnectionRefusedError())
        body = {
            "ok": b'{"code":0,"message":"ok","data":{"route":"small"}}', "bad json": b"not json",
            "bad label": b'{"route":"unknown"}',
        }[text]
        yield SimpleNamespace(status=200, read=lambda: body)

    monkeypatch.setattr(benchmark, "open_request", stub_urlopen)
    texts = ["ok", "422", "503", "timeout", "transport", "bad json", "bad label"]
    run = benchmark.run_case(url, [{"text": text, "route": "large"} for text in texts], 4, 0, 2)
    assert run["http"]["request_count"] == 7
    assert run["http"]["success_count"] == 1
    assert run["http"]["error_count"] == 6
    assert run["http"]["status_counts"] == {"200": 3, "422": 1, "503": 1}
    assert run["http"]["errors_by_type"] == {
        "http_422": 1, "http_503": 1, "timeout": 1, "transport": 1, "invalid_json": 1, "invalid_response": 1,
    }
    assert run["quality"]["sample_count"] == 1
    assert run["quality"]["confusion_matrix_rows_are_truth"]["large"] == {"small": 1, "large": 0}
    assert run["quality"]["large_misrouted_to_small_rate"] == 1
    assert [record["text"] for record in run["records"]] == texts
    for percentile in (50, 95, 99):
        assert run["http"][f"latency_ms_p{percentile}"] == run["records"][0]["latency_ms"]


def test_cli_runs_all_default_levels_and_persists_failed_lanes(tmp_path, monkeypatch):
    path = tmp_path / "report.json"
    codes = iter((503, 200, 200, 200, 200, 200))

    @contextmanager
    def stub_urlopen(request, timeout):
        status = next(codes, 503)
        if status != 200:
            raise HTTPError(request.full_url, status, "", None, None)
        yield SimpleNamespace(status=200, read=lambda: b'{"code":0,"message":"ok","data":{"route":"small"}}')

    monkeypatch.setattr(benchmark, "open_request", stub_urlopen)
    monkeypatch.setattr("sys.argv", ["benchmark", "--output", str(path)])
    with pytest.raises(SystemExit) as exc:
        benchmark.main()
    assert exc.value.code == 1
    original = path.read_bytes()
    report = json.loads(original)
    assert report["provisional_labels"] is True
    assert list(report["runs"]) == ["1", "4", "8"]
    assert report["warmup_per_case"] == 5
    assert report["runs"]["1"]["http"]["success_count"] == 1
    for concurrency in ("1", "4", "8"):
        assert report["runs"][concurrency]["http"]["request_count"] == 60
    for concurrency in ("4", "8"):
        run = report["runs"][concurrency]
        assert run["http"]["latency_ms_p99"] is None
        assert run["quality"]["macro_f1"] is None
        assert len(run["warmup_errors"]) == 5
    with pytest.raises(SystemExit) as exc:
        benchmark.main()
    assert exc.value.code == 2
    assert path.read_bytes() == original


def test_custom_labels_are_not_tagged_as_the_tentative_fixture(tmp_path, monkeypatch):
    path = tmp_path / "report.json"
    source = tmp_path / "benchmark_cases.jsonl"
    source.write_text('{"text":"custom question","route":"small"}\n')
    monkeypatch.setattr("sys.argv", ["benchmark", "--input", str(source), "--output", str(path)])
    monkeypatch.setattr(benchmark, "run_case", lambda *_: {"http": {"error_count": 0}, "warmup_errors": []})
    benchmark.main()
    assert json.loads(path.read_text())["provisional_labels"] is False
