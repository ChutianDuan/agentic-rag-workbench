import hashlib
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pymysql
import pytest

from application.rag.core.errors import AppError
from application.rag.infra import storage
from application.rag.modules.documents import service
from scripts import relocate_uploads


def test_upload_record_survives_moving_project(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(storage, "STORAGE_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(storage, "UPLOAD_DIR", str(tmp_path / "data/uploads"))
    recorded = {}
    monkeypatch.setattr(service, "create_document_record", lambda **kw: recorded.update(kw) or 11)
    request = SimpleNamespace(filename="demo.md", content_type="text/markdown", file=io.BytesIO(b"abc"))
    assert service.save_uploaded_document(5, request)["doc_id"] == 11
    assert Path(recorded["storage_path"]).parent == Path("data/uploads")
    target = tmp_path / "moved"
    target.mkdir()
    (tmp_path / "data").rename(target / "data")
    monkeypatch.setattr(storage, "PROJECT_ROOT", target)
    assert Path(storage.resolve_storage_path(recorded["storage_path"])).read_bytes() == b"abc"
    external = tmp_path / "external" / "a.md"
    assert storage.document_path(str(external)) == str(external)


def test_collision_and_failed_insert_preserve_original(tmp_path, monkeypatch):
    file = tmp_path / "sample.md"
    file.write_bytes(b"original")
    with pytest.raises(FileExistsError):
        storage.save_bytes_to_path(b"replace", str(file))
    assert file.read_bytes() == b"original"
    new = tmp_path / "new.md"
    monkeypatch.setattr(service, "build_upload_path", lambda name: str(new))
    monkeypatch.setattr(service, "create_document_record", MagicMock(side_effect=pymysql.err.IntegrityError(1062, "private")))
    request = SimpleNamespace(filename="demo.md", content_type="text/markdown", file=io.BytesIO(b"abc"))
    with pytest.raises(AppError) as error:
        service.save_uploaded_document(5, request)
    assert error.value.http_status == 409
    assert "private" not in str(error.value) and not new.exists()


def test_only_exact_verified_uploads_can_be_relocated(tmp_path):
    old, root = tmp_path / "previous", tmp_path / "workspace"
    folder = root / "data/uploads"
    folder.mkdir(parents=True)
    (folder / "ok.md").write_bytes(b"abc")
    (folder / "second.md").write_bytes(b"abc")
    (folder / "bad.md").write_bytes(b"abd")
    (folder / "link.md").symlink_to(folder / "ok.md")
    paths = [old / "data/uploads/ok.md", Path("uploads/second.md"), old / "data/uploads/bad.md",
             Path("uploads/link.md"), Path("uploads/unknown.md"), Path("data/uploads/occupied.md"),
             Path("other/ok.md"), Path("uploads/subdir/ok.md")]
    rows = [dict(id=i, storage_path=str(path), size_bytes=3, sha256=hashlib.sha256(b"abc").hexdigest().upper())
            for i, path in enumerate(paths, 1)]
    plan = relocate_uploads.plan(rows, old, root)
    assert [r["id"] for r in plan] == [1, 2]
    assert [r["new_path"] for r in plan] == ["data/uploads/ok.md", "data/uploads/second.md"]
    assert rows[0]["storage_path"].startswith(str(old))
    assert not relocate_uploads.plan([{**rows[0], "size_bytes": 9}], old, root)


@pytest.mark.parametrize("other", ["another_old", "relative", "absolute", "normalized"])
def test_relocation_skips_ambiguous_and_already_owned_targets(tmp_path, other):
    old, root = tmp_path / "previous", tmp_path / "workspace"
    target = root / "data/uploads/one.md"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"one")
    paths = {
        "another_old": "uploads/one.md",
        "relative": "data/uploads/one.md",
        "absolute": str(target),
        "normalized": "data/other/../uploads/one.md",
    }
    row = dict(id=1, storage_path=str(old / "data/uploads/one.md"), size_bytes=3,
               sha256=hashlib.sha256(b"one").hexdigest())
    other_row = {**row, "id": 2, "storage_path": paths[other]}
    assert relocate_uploads.plan([row, other_row], old, root) == []
    assert relocate_uploads.plan([other_row, row], old, root) == []


def test_path_backup_is_exclusive_and_stale_rows_abort_transaction(tmp_path):
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.rowcount = 0
    backup = tmp_path / "path-backup.json"
    change = {"id": 1, "storage_path": "/before/a", "new_path": "data/uploads/a", "sha256": "a" * 64, "size_bytes": 3}
    with pytest.raises(RuntimeError, match="changed"):
        relocate_uploads.apply(conn, [change], backup, snapshot=[])
    assert (backup.stat().st_mode & 0o777) == 0o600
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    with pytest.raises(FileExistsError):
        relocate_uploads.apply(conn, [change], backup, snapshot=[])
    assert cursor.execute.call_count == 2


def test_intervening_owner_aborts_before_first_update(tmp_path):
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [{"id": 1}, {"id": 2}]
    with pytest.raises(RuntimeError, match="paths changed"):
        relocate_uploads.apply(conn, [{"id": 1}], tmp_path / "snapshot.json", snapshot=[{"id": 1}])
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    cursor.execute.assert_called_once()
    assert cursor.execute.call_args.args[0].endswith("FOR UPDATE")
