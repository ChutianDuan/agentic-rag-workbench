"""Verify the selected model target and launcher without contacting any service."""

import os
import runpy
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: None)
    for key in tuple(os.environ):
        if key.startswith(("LLM_", "VLLM_", "ROUTER_LLM_", "EMBEDDING_")):
            monkeypatch.delenv(key)

    def load(**values):
        for key, value in values.items():
            monkeypatch.setenv(key, value)
        return runpy.run_path(str(ROOT / "application/rag/core/config.py"))

    return load


@pytest.mark.parametrize(("provider", "base", "model", "key"), [
    ("api", "https://model.test/service/v4", "remote", "remote-token"),
    ("local", "http://localhost:9100/v1", "local-model", "local-token"),
])
def test_selected_endpoint_pairs_model_and_credentials(settings, provider, base, model, key):
    config = settings(
        LLM_PROVIDER=provider,
        LLM_BASE_URL="https://model.test/service/v4/", LLM_MODEL="remote", LLM_API_KEY="remote-token",
        VLLM_BASE_URL="http://localhost:9100/v1/", VLLM_SERVED_MODEL_NAME="local-model",
        VLLM_API_KEY="local-token", EMBEDDING_API_KEY="embedding-token",
        ROUTER_LLM_BASE_URL=base + "/",
    )
    assert config["LLM_PROVIDER"] == provider
    assert (config["LLM_BASE_URL"], config["LLM_MODEL"], config["LLM_API_KEY"]) == (base, model, key)
    assert config["ROUTER_LLM_API_KEY"] == key
    assert config["EMBEDDING_API_KEY"] == "embedding-token"


def test_default_api_does_not_select_a_local_endpoint_or_invent_a_remote_target(settings):
    config = settings(VLLM_API_KEY="local-token", VLLM_SERVED_MODEL_NAME="private-model")
    assert config["LLM_PROVIDER"] == "api"
    assert not any(config[key] for key in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY"))


@pytest.mark.parametrize("target", ["https://other.test/v1", "https://model.test/v2", "http://model.test/v1"])
def test_router_never_inherits_credentials_for_another_base(settings, target):
    config = settings(LLM_BASE_URL="https://model.test/v1", LLM_API_KEY="remote-token", ROUTER_LLM_BASE_URL=target)
    assert config["ROUTER_LLM_API_KEY"] == config["EMBEDDING_API_KEY"] == ""


def test_local_mode_uses_its_own_port_and_never_inherits_api_credentials(settings):
    values = {"LLM_PROVIDER": "local", "LLM_API_KEY": "remote-token", "VLLM_PORT": "9900"}
    with pytest.raises(ValueError, match="VLLM_SERVED_MODEL_NAME"):
        settings(**values)
    config = settings(**values, VLLM_SERVED_MODEL_NAME="served")
    assert config["LLM_BASE_URL"] == "http://127.0.0.1:9900/v1"
    assert config["ROUTER_LLM_BASE_URL"] == config["LLM_BASE_URL"]
    assert config["LLM_API_KEY"] == config["ROUTER_LLM_API_KEY"] == ""


@pytest.mark.parametrize("provider", ["", "unknown", "vllm", "openai_compatible"])
def test_unsupported_provider_fails_early(settings, provider):
    with pytest.raises(ValueError, match="LLM_PROVIDER must be api or local"):
        settings(LLM_PROVIDER=provider)


@pytest.mark.parametrize("url", [
    "https://private@host.test/v1", "https://host.test/v1?key=private",
    "https://host.test:private", "https://host.test/v1/chat/completions", "/",
])
def test_malformed_url_is_not_echoed(settings, url):
    with pytest.raises(ValueError, match="LLM_BASE_URL") as exc:
        settings(LLM_BASE_URL=url)
    assert "private" not in str(exc.value)


@pytest.fixture
def launch(tmp_path):
    # The copied scripts can only load a config inside this empty test root.
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("start_vllm.sh", "env.sh"):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    commands = {
        "curl": """
            [[ "$*" != *-token* ]] || exit 2
            [[ "$(cat)" == "Authorization: Bearer remote-token" ]] || exit 3
            [[ "${!#}" == "https://model.test/v1/models" ]] || exit 4
            printf '%s' "${TEST_STATUS:-200}"
        """,
        "vllm": """
            [[ "$VLLM_API_KEY" == local-token && -z "$LLM_API_KEY" ]] || exit 2
            printf 'CUDA=%s %s\\n' "$CUDA_VISIBLE_DEVICES" "$*"
        """,
    }
    for command, body in commands.items():
        stub = tmp_path / command
        stub.write_text("#!/bin/bash\n" + body)
        stub.chmod(0o700)

    def run(*args, **env):
        process = subprocess.run(
            ["bash", "scripts/start_vllm.sh", *args], cwd=tmp_path,
            text=True, capture_output=True, timeout=5,
            env={
                "PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path),
                "LLM_BASE_URL": "https://model.test/v1/", "LLM_MODEL": "remote",
                "LLM_API_KEY": "remote-token", "LLM_API_CHECK_STRICT": "true",
                "VLLM_API_KEY": "local-token", "VLLM_MODEL_PATH": "./models/qwen",
                "VLLM_SERVED_MODEL_NAME": "model", "VLLM_CUDA_VISIBLE_DEVICES": "4",
                "VLLM_ENV": "fixture", "CONDA_DEFAULT_ENV": "fixture", **env,
            },
        )
        assert "-token" not in process.stdout + process.stderr
        return process

    return run


def test_api_probe_and_invalid_modes_never_launch_vllm(launch):
    result = launch()
    assert result.returncode == 0 and "/models reachable" in result.stdout
    assert "CUDA=" not in result.stdout
    assert launch(TEST_STATUS="401").returncode != 0
    assert launch(TEST_STATUS="404", LLM_API_CHECK_STRICT="false").returncode == 0
    assert launch(LLM_BASE_URL="https://remote-token@model.test/v1").returncode != 0
    assert launch(LLM_PROVIDER="other-token").returncode != 0
    assert launch(LLM_PROVIDER="").returncode != 0


def test_only_explicit_local_mode_forwards_vllm_arguments(launch):
    result = launch("--enforce-eager", "--max-num-seqs", "2", LLM_PROVIDER="local", VLLM_MAX_MODEL_LEN="8192")
    assert result.returncode == 0, result.stderr
    assert "CUDA=4 serve ./models/qwen" in result.stdout
    assert "--served-model-name model" in result.stdout
    assert "--max-model-len 8192 --enforce-eager --max-num-seqs 2" in result.stdout
    assert "--api-key" not in result.stdout
    assert launch("--api-key", "cli-token", LLM_PROVIDER="local").returncode != 0
    assert launch(LLM_PROVIDER="local", VLLM_SERVED_MODEL_NAME="").returncode != 0
