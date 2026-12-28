from pathlib import Path
from types import SimpleNamespace

import pytest

from application.rag.core.errors import AppError
from application.rag.modules.retrieval import lancedb_service
from application.rag.retrieval.vector_store import lancedb_store
from application.rag.retrieval.vector_store.base import VectorRecord
from application.rag.retrieval.vector_store.lancedb_store import LanceDBVectorStore


class FakeLanceDBStore:
    def __init__(self, refs=None):
        self.refs = refs or []
        self.deleted_chunk_ids = []

    def capacity(self, document_sample_limit=20):
        return {
            "index_type": "lancedb",
            "uri": "/tmp/lancedb",
            "table_name": "chunk_vectors",
            "table_exists": True,
            "vector_count": len(self.refs),
            "row_count": len(self.refs),
            "document_count": 1,
            "dimension": 2,
            "status_counts": {"indexed": len(self.refs)},
            "top_documents": [{"doc_id": 7, "vector_count": len(self.refs)}],
            "disk_bytes": 12,
            "path_exists": True,
        }

    def list_vector_refs(self, document_ids=None, limit=None):
        refs = list(self.refs)
        if document_ids:
            allowed = {int(item) for item in document_ids}
            refs = [ref for ref in refs if int(ref["document_id"]) in allowed]
        if limit is not None:
            refs = refs[: int(limit)]
        return refs

    def delete_chunk_ids(self, chunk_ids):
        self.deleted_chunk_ids.extend(int(item) for item in chunk_ids)
        return len(self.deleted_chunk_ids)


def test_lancedb_index_status_reports_missing_and_orphan_vectors(monkeypatch):
    store = FakeLanceDBStore(
        refs=[
            {
                "chunk_id": 10,
                "document_id": 7,
                "chunk_index": 0,
                "status": "indexed",
            },
            {
                "chunk_id": 99,
                "document_id": 7,
                "chunk_index": 8,
                "status": "indexed",
            },
        ]
    )
    monkeypatch.setattr(lancedb_service, "_lancedb_store", lambda: store)
    monkeypatch.setattr(
        lancedb_service,
        "get_document_by_id",
        lambda doc_id: {
            "id": doc_id,
            "user_id": 1,
            "filename": "note.md",
            "status": "uploaded",
            "index_status": "indexed",
            "error_message": None,
            "created_at": None,
            "updated_at": None,
        },
    )
    monkeypatch.setattr(
        lancedb_service,
        "get_document_chunk_stats",
        lambda doc_id: {
            "chunk_count": 2,
            "embedding_status_counts": {"embedded": 2},
            "vector_index_status_counts": {"indexed": 2},
        },
    )
    monkeypatch.setattr(
        lancedb_service,
        "list_chunk_refs_by_doc_id",
        lambda doc_id: [{"id": 10, "doc_id": doc_id}, {"id": 11, "doc_id": doc_id}],
    )
    monkeypatch.setattr(lancedb_service, "get_document_index_by_doc_id", lambda doc_id: None)
    monkeypatch.setattr(lancedb_service, "get_latest_vector_index_job", lambda doc_id: None)

    result = lancedb_service.get_lancedb_index_status(doc_id=7)

    assert result["status"] == "degraded"
    assert result["healthy"] is False
    assert set(result["health"]["reasons"]) == {"missing_vectors", "orphan_vectors"}
    assert result["consistency"]["missing_chunk_ids"] == [11]
    assert result["consistency"]["orphan_chunk_ids"] == [99]
    assert result["lancedb"]["vector_count"] == 2


def test_cleanup_lancedb_orphan_vectors_deletes_only_orphans(monkeypatch):
    store = FakeLanceDBStore(
        refs=[
            {"chunk_id": 1, "document_id": 10, "chunk_index": 0, "status": "indexed"},
            {"chunk_id": 2, "document_id": 20, "chunk_index": 0, "status": "indexed"},
            {"chunk_id": 3, "document_id": 30, "chunk_index": 0, "status": "indexed"},
        ]
    )
    monkeypatch.setattr(lancedb_service, "_lancedb_store", lambda: store)
    monkeypatch.setattr(
        lancedb_service,
        "list_existing_chunk_refs",
        lambda chunk_ids: {1: 10, 2: 99},
    )

    dry_run = lancedb_service.cleanup_lancedb_orphan_vectors(dry_run=True, limit=10)
    assert dry_run["orphan_chunk_ids"] == [2, 3]
    assert dry_run["deleted_count"] == 0
    assert store.deleted_chunk_ids == []

    result = lancedb_service.cleanup_lancedb_orphan_vectors(dry_run=False, limit=10)
    assert result["orphan_count"] == 2
    assert result["deleted_count"] == 2
    assert store.deleted_chunk_ids == [2, 3]
    assert {item["reason"] for item in result["orphans"]} == {
        "document_mismatch",
        "chunk_missing",
    }


def test_lancedb_backup_and_restore_requires_overwrite_for_existing_path(tmp_path):
    source = tmp_path / "lancedb"
    source.mkdir()
    current_file = source / "current.txt"
    current_file.write_text("current", encoding="utf-8")

    store = LanceDBVectorStore(uri=str(source), table_name="chunk_vectors")
    backup = store.backup(backup_dir=str(tmp_path / "backups"), label="manual")
    backup_path = Path(backup["backup_path"])
    assert backup_path.exists()
    assert (backup_path / "current.txt").read_text(encoding="utf-8") == "current"

    current_file.write_text("changed", encoding="utf-8")
    with pytest.raises(AppError) as exc:
        store.restore(str(backup_path), overwrite=False)
    assert exc.value.http_status == 409

    restored = store.restore(str(backup_path), overwrite=True)
    assert current_file.read_text(encoding="utf-8") == "current"
    assert restored["overwritten"] is True
    saved = Path(restored["pre_restore_backup_path"])
    assert (saved / "current.txt").read_text(encoding="utf-8") == "changed"
    assert restored["restored_bytes"] == backup["backup_bytes"] == len("current")


def _index_dir(path: Path, content: str) -> Path:
    path.mkdir(parents=True)
    (path / "index").write_text(content, encoding="utf-8")
    return path


def test_lancedb_rejects_overlapping_paths_before_creating_directories(tmp_path):
    live = _index_dir(tmp_path / "live", "original")
    snapshot = _index_dir(live / "nested", "snapshot")
    alias = tmp_path / "alias"
    alias.symlink_to(live, target_is_directory=True)
    store = LanceDBVectorStore(uri=str(live))
    for source in (live, snapshot, tmp_path, alias):
        with pytest.raises(AppError, match="overlap"):
            store.restore(str(source), overwrite=True)
    for directory in (live, live / "new", alias / "new"):
        with pytest.raises(AppError, match="overlap"):
            store.backup(str(directory))
    assert {item.name for item in live.iterdir()} == {"index", "nested"}
    assert (live / "index").read_text() == "original"


@pytest.mark.parametrize("invalid", ["empty", "empty_tree", "symlink"])
def test_lancedb_rejects_unusable_backup_without_moving_live_index(tmp_path, invalid):
    live = _index_dir(tmp_path / "live", "original")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    if invalid == "empty_tree":
        _index_dir(snapshot / "subdir", "")
    elif invalid == "symlink":
        (snapshot / "link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(AppError, match="empty|symbolic link"):
        LanceDBVectorStore(uri=str(live)).restore(str(snapshot), overwrite=True)
    assert (live / "index").read_text() == "original"
    assert set(tmp_path.iterdir()) == {live, snapshot}


def test_lancedb_rejects_existing_pre_restore_directory_even_if_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(lancedb_store, "time", SimpleNamespace(strftime=lambda _: "20260101000000"))
    live = _index_dir(tmp_path / "live", "original")
    snapshot = _index_dir(tmp_path / "snapshot", "new")
    previous = tmp_path / "live.pre_restore_20260101000000"
    previous.mkdir()
    with pytest.raises(AppError, match="already exists") as exc:
        LanceDBVectorStore(uri=str(live)).restore(str(snapshot), overwrite=True)
    assert exc.value.http_status == 409
    assert list(previous.iterdir()) == []
    assert (live / "index").read_text() == "original"


@pytest.mark.parametrize("operation", ["backup", "restore", "restore_missing"])
def test_lancedb_partial_copy_never_publishes_or_displaces_index(tmp_path, monkeypatch, operation):
    live = tmp_path / "live"
    if operation != "restore_missing":
        _index_dir(live, "original")
    snapshot = _index_dir(tmp_path / "snapshot", "new")
    store = LanceDBVectorStore(uri=str(live))

    def interrupted_copy(source, destination, **kwargs):
        assert live.exists() == (operation != "restore_missing")
        _index_dir(Path(destination), "partial")
        raise OSError("copy interrupted")

    monkeypatch.setattr(lancedb_store.shutil, "copytree", interrupted_copy)
    before = set(tmp_path.iterdir())
    with pytest.raises(OSError, match="copy interrupted"):
        if operation == "backup":
            store.backup(backup_dir=str(tmp_path))
        else:
            store.restore(str(snapshot), overwrite=True)
    assert set(tmp_path.iterdir()) == before
    assert (snapshot / "index").read_text() == "new"
    if live.exists():
        assert (live / "index").read_text() == "original"


def test_lancedb_failed_install_restores_prior_directory(tmp_path, monkeypatch):
    live = _index_dir(tmp_path / "live", "original")
    snapshot = _index_dir(tmp_path / "snapshot", "new")
    original_rename = Path.rename

    def fail_install(path, destination):
        if destination == live and (path / "index").read_text() == "new":
            raise OSError("install interrupted")
        return original_rename(path, destination)

    monkeypatch.setattr(Path, "rename", fail_install)
    with pytest.raises(OSError, match="install interrupted"):
        LanceDBVectorStore(uri=str(live)).restore(str(snapshot), overwrite=True)
    assert (live / "index").read_text() == "original"
    assert set(tmp_path.iterdir()) == {live, snapshot}


@pytest.mark.parametrize("create_empty_target", [False, True])
def test_lancedb_restore_to_fresh_path_without_overwrite(tmp_path, create_empty_target):
    live = tmp_path / "service" / "live"
    if create_empty_target:
        live.mkdir(parents=True)
    snapshot = _index_dir(tmp_path / "snapshot", "new")
    result = LanceDBVectorStore(uri=str(live)).restore(str(snapshot))
    assert (live / "index").read_text() == "new"
    assert result["pre_restore_backup_path"] is None
    assert not result["overwritten"]
    assert list(live.parent.iterdir()) == [live]


def test_lancedb_restored_index_and_safety_copy_are_searchable(tmp_path):
    pytest.importorskip("lancedb")
    store = LanceDBVectorStore(uri=str(tmp_path / "live"), table_name="vectors")
    store.upsert([VectorRecord(1, 7, 0, "first", "old", "indexed", [1, 0])])
    backup = store.backup()
    store.upsert([VectorRecord(2, 7, 0, "second", "new", "indexed", [0, 1])])
    restored = store.restore(backup["backup_path"], overwrite=True)
    saved = LanceDBVectorStore(uri=restored["pre_restore_backup_path"], table_name="vectors")
    assert [hit.chunk_id for hit in store.search([1, 0], top_k=2)] == [1]
    assert [hit.chunk_id for hit in saved.search([0, 1], top_k=2)] == [2]
    assert restored["restored_bytes"] == backup["backup_bytes"] > 0


def test_lancedb_backup_cannot_replace_an_existing_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(lancedb_store, "time", SimpleNamespace(strftime=lambda _: "20260101000000"))
    live = _index_dir(tmp_path / "live", "original")
    store = LanceDBVectorStore(uri=str(live), table_name="vectors")
    backup = store.backup()
    (live / "index").write_text("changed")
    with pytest.raises(AppError, match="already exists") as exc:
        store.backup()
    assert exc.value.http_status == 409
    assert (Path(backup["backup_path"]) / "index").read_text() == "original"


def test_lancedb_restore_never_moves_a_file_at_the_expected_database_path(tmp_path):
    live = tmp_path / "live"
    live.write_text("keep me")
    snapshot = _index_dir(tmp_path / "snapshot", "new")
    with pytest.raises(AppError, match="directory") as exc:
        LanceDBVectorStore(uri=str(live)).restore(str(snapshot), overwrite=True)
    assert exc.value.http_status == 409
    assert live.read_text() == "keep me"
