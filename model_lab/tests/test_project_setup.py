import json
from pathlib import Path
import subprocess

import pytest

from application.rag.core import config
from project_paths import PROJECT_ROOT


def test_data_paths_are_relative_to_repository(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert PROJECT_ROOT == Path(__file__).resolve().parents[1]
    assert Path(config._resolve_repo_path("data/uploads")) == PROJECT_ROOT / "data/uploads"
    assert Path(config._resolve_repo_path(str(tmp_path))) == tmp_path


@pytest.mark.parametrize("configured", [False, True])
def test_database_initialization_requires_a_password_and_applies_sql_in_order(tmp_path, configured):
    # Record stdin at the mysql boundary without touching any database.
    (tmp_path / "scripts").mkdir()
    for name in ("init_db.sh", "env.sh"):
        (tmp_path / "scripts" / name).symlink_to(PROJECT_ROOT / "scripts" / name)
    (tmp_path / "application").mkdir()
    (tmp_path / "application/db").symlink_to(PROJECT_ROOT / "application/db", target_is_directory=True)
    recorder = tmp_path / "mysql"
    recorder.write_text('#!/usr/bin/env bash\ncat\n', encoding="utf-8")
    recorder.chmod(0o700)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "MYSQL_USER": "test", "MYSQL_ADMIN_USER": "test"}
    if configured:
        env["MYSQL_PASSWORD"] = "test"
    result = subprocess.run(
        ["bash", "scripts/init_db.sh"], cwd=tmp_path, env=env, text=True, capture_output=True,
    )
    if not configured:
        assert result.returncode and "MYSQL_PASSWORD" in result.stderr and not result.stdout
        return
    assert result.returncode == 0, result.stderr
    db = PROJECT_ROOT / "application/db"
    position = 0
    for sql in [db / "init.sql", *sorted(db.glob("[0-9]*.sql"))]:
        contents = sql.read_text(encoding="utf-8")
        assert contents in result.stdout[position:], sql.name
        position = result.stdout.index(contents, position) + len(contents)


@pytest.mark.parametrize("code, ready", [("200", True), ("204", True), ("404", False), ("503", False), ("000", False)])
def test_startup_requires_http_success(code, ready):
    source = (PROJECT_ROOT / "scripts/start_all.sh").read_text()
    function = source[source.index("wait_for_http()"):source.index("http_status()")]
    script = function + """
    START_WAIT_SECONDS=1
    curl() { printf '%s' "$HTTP_CODE"; }
    sleep() { :; }
    wait_for_http gateway http://localhost/health
    """
    result = subprocess.run(["bash", "-c", script], env={"HTTP_CODE": code}, capture_output=True)
    assert (result.returncode == 0) == ready


def test_qwen_shards_are_checked_against_the_local_index(tmp_path):
    from scripts.qwen_weights import check_shards

    index = tmp_path / "model.safetensors.index.json"
    index.write_text(json.dumps({"weight_map": {"weight": "part.safetensors"}}))
    part = tmp_path / "part.safetensors"
    header = json.dumps({"weight": {"data_offsets": [0, 4]}}).encode()
    prefix = len(header).to_bytes(8, "little") + header
    part.write_bytes(prefix + bytes(4))
    assert check_shards(tmp_path) == (1, len(prefix) + 4)
    part.write_bytes(prefix)
    with pytest.raises(ValueError, match="length"):
        check_shards(tmp_path)
    part.write_text("version https://git-lfs.github.com/spec/v1")
    with pytest.raises(ValueError, match="Git LFS"):
        check_shards(tmp_path)
    index.write_text(json.dumps({"weight_map": {"weight": "../part.safetensors"}}))
    with pytest.raises(ValueError, match="Invalid shard name"):
        check_shards(tmp_path)
