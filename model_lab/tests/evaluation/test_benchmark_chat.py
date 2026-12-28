"""Endpoint selection and failure reporting for the direct chat benchmark."""

import io
import json

import pytest

from evaluation import benchmark_chat as bench
from evaluation.client import ServerError, is_loopback_endpoint, parse_sse_line
from evaluation.common import percentile


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    for name in ("LLM_PROVIDER", "VLLM_PORT", "VLLM_BASE_URL", "VLLM_SERVED_MODEL_NAME", "VLLM_API_KEY",
                 "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_percentile_uses_linear_interpolation():
    assert percentile([], 0.95) is None
    assert percentile([2.0], 0.95) == 2.0
    assert percentile([1.0, 3.0], 0.50) == 2.0


def test_parse_sse_line_handles_delta_done_and_comments():
    payload, done = parse_sse_line('data: {"choices":[{"delta":{"content":"hi"}}]}')
    assert done is False
    assert payload["choices"][0]["delta"]["content"] == "hi"
    assert parse_sse_line("data: [DONE]") == (None, True)
    assert parse_sse_line(": keep-alive") == (None, False)


@pytest.mark.parametrize("args", [[], ["--requests", "0", "--model", "test-model"]])
def test_missing_model_and_nonpositive_count_are_rejected(args):
    with pytest.raises(SystemExit):
        bench.parse_args(args)


def test_llm_configured_on_default_local_address(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9000/v1")
    monkeypatch.setenv("LLM_API_KEY", "local-fixture")
    monkeypatch.setenv("LLM_MODEL", "env-model")
    selected = bench.parse_args([])
    assert selected.api_key == "local-fixture" and selected.model == "env-model"


def test_config_pairs_credentials_with_selected_endpoint(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/model/v4")
    monkeypatch.setenv("LLM_API_KEY", "remote-fixture")
    monkeypatch.setenv("LLM_MODEL", "env-model")
    remote = bench.parse_args([])
    assert remote.endpoint == "http://llm.test/model/v4/chat/completions"
    assert remote.api_key == "remote-fixture" and remote.model == "env-model"
    monkeypatch.setenv("VLLM_API_KEY", "local-fixture")
    monkeypatch.setenv("VLLM_SERVED_MODEL_NAME", "local")
    monkeypatch.setenv("VLLM_BASE_URL", "http://localhost:9900/")
    local = bench.parse_args(["--model", "explicit"])
    assert local.endpoint == "http://localhost:9900/v1/chat/completions"
    assert local.api_key == "local-fixture" and local.model == "explicit"
    other = bench.parse_args(["--model", "custom", "--base-url", "https://custom.test/v1"])
    assert not other.api_key


@pytest.mark.parametrize("same_target", [False, True])
def test_selected_provider_resolves_the_right_model_and_key(monkeypatch, same_target):
    monkeypatch.setenv("VLLM_BASE_URL", "http://localhost:9000")
    monkeypatch.setenv("VLLM_API_KEY", "local-key")
    monkeypatch.setenv("VLLM_SERVED_MODEL_NAME", "local")
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:9000/v1" if same_target else "https://other.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "api-key")
    monkeypatch.setenv("LLM_MODEL", "remote")
    for provider, model in [("api", "remote"), ("local", "local")]:
        monkeypatch.setenv("LLM_PROVIDER", provider)
        selected = bench.parse_args([])
        assert selected.model == model and selected.api_key == provider + "-key"
    explicit = bench.parse_args(["--base-url", "https://new.test/v1", "--model", "new", "--api-key", "new-key"])
    assert explicit.api_key == "new-key"


def test_api_mode_never_silently_selects_local(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "api")
    monkeypatch.setenv("VLLM_SERVED_MODEL_NAME", "local")
    with pytest.raises(SystemExit):
        bench.parse_args([])


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("http://localhost:9000/v1/chat/completions", True),
        ("http://127.0.0.1:9000/v1/chat/completions", True),
        ("http://[::1]:9000/v1/chat/completions", True),
        ("https://model.example/v1/chat/completions", False),
    ],
)
def test_loopback_endpoint_detection(endpoint, expected):
    assert is_loopback_endpoint(endpoint) is expected


def test_http_error_is_redacted(monkeypatch):
    def unavailable(*args):
        raise ServerError(503, "unavailable fixture-key")

    monkeypatch.setattr(bench, "request_server", unavailable)
    monkeypatch.setenv("VLLM_API_KEY", "fixture-key")
    result = bench.measure_request(bench.parse_args(["--model", "test-model"]), stream=False)
    assert "HTTP 503" in result["error"]
    assert "fixture-key" not in result["error"]


def test_stream_collects_ttft_ttfc_and_usage(monkeypatch):
    raw = (
        b'data: {"choices":[{"delta":{"reasoning":"think"}}]}\n'
        b'data: {"choices":[{"delta":{"content":"hello"}}]}\n'
        b'data: {"choices":[],"usage":{"completion_tokens":2}}\n'
        b'data: [DONE]\n'
    )
    monkeypatch.setattr(bench, "request_server", lambda *a: io.BytesIO(raw))
    result = bench.measure_request(bench.parse_args(["--model", "test-model"]), stream=True)
    assert 0 <= result["ttft_seconds"] <= result["ttfc_seconds"]
    assert result["response_chars"] == 5
    assert result["completion_tokens"] == 2


def test_missing_usage_has_no_token_rate(monkeypatch):
    content = b'data: {"choices":[{"delta":{"content":"hello"}}]}\ndata: [DONE]\n'
    monkeypatch.setattr(bench, "request_server", lambda *a: io.BytesIO(content))
    report = bench.run_phase(bench.parse_args(["--model", "test-model"]), "stream")
    assert report["completion_tokens"]["count"] == 0
    assert report["decode_tokens_per_second"]["count"] == 0


@pytest.mark.parametrize(("success_count", "exit_code"), [(2, 0), (1, 1), (0, 1)])
def test_any_failed_request_fails_the_command(monkeypatch, capsys, tmp_path, success_count, exit_code):
    phase = {"mode": "stream", "request_count": 2, "success_count": success_count}
    monkeypatch.setattr(bench, "run_phase", lambda args, mode: phase)
    path = tmp_path / "chat.json"
    argv = ["--mode", "stream", "--model", "test-model", "--requests", "2", "--output", str(path)]
    assert bench.main(argv) == exit_code
    assert json.loads(capsys.readouterr().out)["summary"]["failed_requests"] == 2 - success_count
    with pytest.raises(SystemExit):
        bench.main(argv)
