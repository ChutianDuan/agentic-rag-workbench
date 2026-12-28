"""Run the stack commands in a temporary project with no service or network access."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def stack(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("env.sh", "start_all.sh", "e2e_all.sh", "e2e_ingest.sh"):
        shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts" / name, scripts / name)
    (tmp_path / "README.md").write_text("fixture")

    def run(commands, **env):
        # Only the test Bash is our session leader. Signal and service calls are stubs.
        setup = """
            kill() { echo "signal $*" >>actions; }
            setsid() { echo "launch $*" >>actions; return 1; }
            curl() { echo "request $*" >>actions; return 1; }
            source scripts/start_all.sh help >/dev/null
        """
        return subprocess.run(
            ["bash", "-c", setup + commands], cwd=tmp_path, start_new_session=True,
            env={"PATH": "/usr/bin:/bin", "STOP_WAIT_SECONDS": "1", **env},
            capture_output=True, text=True, timeout=10,
        )

    return run


@pytest.mark.parametrize("change", [
    'echo "$$"', 'echo 0', 'echo 1', 'echo "$pid $name $boot 0 $root"',
    'echo "$pid $name old $ticks $root"', 'echo "$pid worker $boot $ticks $root"',
    'echo "$pid $name $boot $ticks /different/project"',
])
def test_refuses_stale_or_unverifiable_records(tmp_path, stack, change):
    result = stack(f"""
        read -r pid name boot ticks root <<< "$(process_record api "$$")"
        {change} >.run/api.pid
        source scripts/start_all.sh status api
        source scripts/start_all.sh restart api
    """)
    assert result.returncode != 0 and "unverified" in result.stdout
    assert (tmp_path / ".run/api.pid").exists()
    assert not (tmp_path / "actions").exists()


def test_repeated_start_does_not_stop_existing_service_on_failed_probe(tmp_path, stack):
    result = stack("""
        process_record api "$$" >.run/api.pid
        source scripts/start_all.sh start api
    """, FRONTEND_HOST="::1", FRONTEND_PORT="5199")
    assert result.returncode == 0 and "already running" in result.stdout
    assert "http://[::1]:5199" in result.stdout
    assert not (tmp_path / "actions").exists()


def test_identity_is_checked_again_before_forced_shutdown(tmp_path, stack):
    result = stack("""
        process_record worker "$$" >.run/worker.pid
        sleep() { process_record() { echo "different instance"; }; }
        source scripts/start_all.sh stop worker
    """)
    assert result.returncode == 0, result.stderr
    [signal] = (tmp_path / "actions").read_text().splitlines()
    assert signal.startswith("signal -TERM -- -")


def test_concurrent_stack_changes_are_refused(tmp_path, stack):
    result = stack("""
        exec 8>.run/manager.lock
        flock -n 8
        source scripts/start_all.sh start worker
    """)
    assert result.returncode != 0 and "in progress" in result.stderr
    assert not (tmp_path / "actions").exists()


def test_mock_service_does_not_inherit_manager_lock(tmp_path, stack):
    result = stack("""
        exec 9>.run/manager.lock
        flock -n 9
        setsid() {
          [[ ! -e /proc/$BASHPID/fd/9 ]] || exit 1
          echo "$BASHPID" >launched
        }
        process_record() { echo "$2 $1 boot 42 $REPO_ROOT"; }
        sleep() { :; }
        start_named worker
        wait
    """)
    assert result.returncode == 0, result.stderr
    pid = (tmp_path / "launched").read_text().strip()
    assert (tmp_path / ".run/worker.pid").read_text().strip() == f"{pid} worker boot 42 {tmp_path}"


def test_process_must_lead_its_own_session(stack):
    result = stack("""
        (process_record api "$BASHPID")
    """)
    assert result.returncode == 2


def run_e2e(stack, script, changes=None, **env):
    data = {
        "id": 1, "session_id": 1, "doc_id": 1, "task_id": "job", "state": "SUCCESS",
        "user_id": 1, "index_status": "indexed", "hits": [{"doc_id": 1, "chunk_id": 1}],
        "items": [{"role": "assistant", "content": "ok", "status": "SUCCESS",
                   "citations": [{"doc_id": 1, "chunk_id": 1}]}],
        "system": {}, "services": {}, "throughput": {},
    }
    data.update(changes or {})
    return stack("""
        curl() {
          for arg in "$@"; do
            if [[ "$arg" == http* ]]; then echo "$arg" >>requests; fi
          done
          echo "$REPLY_JSON"
        }
        export -f curl
        bash scripts/""" + script, REPLY_JSON=json.dumps(dict(code=0, message="ok", data=data)), **env)


@pytest.mark.parametrize("script", ["start_all.sh e2e", "e2e_all.sh", "e2e_ingest.sh"])
@pytest.mark.parametrize("explicit", [False, True])
def test_end_to_end_uses_the_same_custom_service_urls(tmp_path, stack, script, explicit):
    env = {"APP_HOST": "0.0.0.0", "APP_PORT": "8100", "GATEWAY_LISTEN_HOST": "::", "GATEWAY_LISTEN_PORT": "8180"}
    if explicit:
        env.update(PYTHON_BASE_URL="https://api.example/", GATEWAY_BASE_URL="https://gateway.example/")
    result = run_e2e(stack, script, **env)
    assert result.returncode == 0, result.stderr
    requests = (tmp_path / "requests").read_text().splitlines()
    gateway = "https://gateway.example" if explicit else "http://[::1]:8180"
    api = "https://api.example" if explicit else "http://127.0.0.1:8100"
    assert f"{gateway}/v1/documents" in requests and f"{gateway}/v1/tasks/job" in requests
    if script != "e2e_ingest.sh":
        assert f"{api}/internal/search" in requests
    assert all(url.startswith(f"{gateway}/v1/") or url == f"{api}/internal/search" for url in requests)


@pytest.mark.parametrize("changes, error", [
    ({"index_status": "pending"}, "index is not ready"),
    ({"user_id": 2}, "owner mismatch"),
    ({"items": []}, "exactly one saved assistant"),
    ({"items": [{"role": "assistant", "status": "SUCCESS", "content": "answer"}]}, "citations missing"),
    ({"items": [{"role": "assistant", "status": "SUCCESS", "content": "answer",
                 "citations": [{"doc_id": 2, "chunk_id": 1}]}]}, "outside uploaded document"),
    ({"hits": [{"doc_id": 1, "chunk_id": 2}]}, "did not return the cited chunk"),
    ({"throughput": None}, "invalid monitor overview"),
])
def test_end_to_end_rejects_inconsistent_results(stack, changes, error):
    result = run_e2e(stack, "e2e_all.sh", changes=changes)
    assert result.returncode != 0 and error in result.stderr
    assert "[DONE]" not in result.stdout
