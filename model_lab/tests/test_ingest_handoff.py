import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from application.rag.core.errors import AppError
from application.rag.modules.ingest import service
from application.rag.modules.tasks import progress as task_progress, repo
from application.rag.tasks import index_tasks
from test_current_schema import database


def test_parse_does_not_publish_success_before_embedding_is_queued(monkeypatch):
    progress = []
    monkeypatch.setattr(service, "_get_document_or_raise", lambda _id: {
        "filename": "notes.txt", "storage_path": "notes.txt",
    })
    monkeypatch.setattr(service, "update_document_status", lambda *a, **kw: None)
    monkeypatch.setattr(service, "extract_text_from_document", lambda **kw: "sample")
    monkeypatch.setattr(service, "delete_chunks_by_doc_id", lambda _id: None)
    monkeypatch.setattr(service, "bulk_insert_chunks", lambda _id, chunks: len(chunks))
    monkeypatch.setattr(task_progress, "update_task_record", lambda **row: progress.append(row))
    result = service.parse_document_for_chunks(5, "parse")
    assert result["next_stage"] == "build_embedding_task"
    assert all(row["state"] != "SUCCESS" for row in progress)


@pytest.mark.parametrize("failure", ["record", "lost", "already_completed", None])
def test_embedding_dispatch_updates_parent_and_child(database, monkeypatch, failure):
    database.execute("INSERT INTO documents(id,index_status) VALUES (7,'parsed')")
    repo.create_task_record("parent", "parse_document", "document", 7, "PROGRESS", progress=90)
    dispatched = []

    def create(**row):
        raise RuntimeError("record")

    def dispatch(**request):
        parent = repo.get_task_by_celery_id("parent")
        assert parent["state"] == "PROGRESS"
        assert parent["meta_json"]["embedding_task_id"] == request["task_id"]
        assert request["retry"] is False
        assert request["kwargs"] == {"doc_id": 7, "parse_timings_ms": timings}
        dispatched.append(request["task_id"])
        if failure == "already_completed":
            repo.update_task_record(request["task_id"], state="SUCCESS", progress=100, meta={"stage": "indexed"})
            database.execute("UPDATE documents SET index_status='indexed' WHERE id=7")
        if failure:
            raise TimeoutError("lost reply")

    timings = {"text_extract_ms": 11, "chunking_ms": 2, "chunk_insert_ms": 0}
    monkeypatch.setattr(index_tasks, "parse_document_for_chunks", lambda **kw: {
        "chunk_count": 1, "timings_ms": timings,
    })
    if failure == "record":
        monkeypatch.setattr(index_tasks, "create_task_record", create)
    monkeypatch.setattr(index_tasks.build_embedding_task, "apply_async", dispatch)
    task = index_tasks.parse_document_task
    task.push_request(id="parent")
    try:
        if failure == "record":
            with pytest.raises(RuntimeError, match="record"):
                task.run(doc_id=7)
            assert repo.get_task_by_celery_id("parent")["state"] == "FAILURE"
            assert not dispatched
            assert database.execute("SELECT index_status FROM documents").fetchone()["index_status"] == "failed"
        elif failure:
            with pytest.raises(AppError, match="submission unconfirmed") as error:
                task.run(doc_id=7)
            assert dispatched == [error.value.data["task_id"]]
            parent = repo.get_task_by_celery_id("parent")
            assert parent["state"] == "PROGRESS" and parent["meta_json"]["embedding_task_id"] == dispatched[0]
            child = repo.get_task_by_celery_id(dispatched[0])
            status = database.execute("SELECT index_status FROM documents").fetchone()["index_status"]
            if failure == "lost":
                assert child["state"] == "PENDING" and child["meta_json"]["stage"] == "submission_unconfirmed"
                assert child["meta_json"]["parent_task_id"] == "parent" and status == "parsed"
            else:
                assert child["state"] == "SUCCESS" and child["meta_json"]["stage"] == status == "indexed"
        else:
            result = task.run(doc_id=7)
            parent = repo.get_task_by_celery_id("parent")
            assert parent["state"] == "SUCCESS" and parent["meta_json"] == result
            assert dispatched == [result["embedding_task_id"]]
            assert result["embedding_db_task_id"] == repo.get_task_by_celery_id(dispatched[0])["id"]
    finally:
        task.pop_request()


def test_parent_progress_write_failure_does_not_drop_recorded_child(database, monkeypatch):
    monkeypatch.setattr(index_tasks, "parse_document_for_chunks", lambda **kw: {"timings_ms": {}})
    monkeypatch.setattr(index_tasks, "update_task_record", Mock(side_effect=[OSError("lost link"), None]))
    publish = Mock()
    monkeypatch.setattr(index_tasks.build_embedding_task, "apply_async", publish)
    task = index_tasks.parse_document_task
    task.push_request(id="parent")
    try:
        child_id = task.run(doc_id=7)["embedding_task_id"]
    finally:
        task.pop_request()
    publish.assert_called_once_with(kwargs={"doc_id": 7, "parse_timings_ms": {}}, task_id=child_id, retry=False)
    assert repo.get_task_by_celery_id(child_id)["meta_json"]["parent_task_id"] == "parent"


@pytest.mark.parametrize("state,returncode", [("SUCCESS", 0), ("FAILURE", 1)])
def test_e2e_poller_follows_embedding_child(state, returncode):
    script = """
        source scripts/env.sh
        child_state="$1"
        curl() {
          case "${!#}" in
            */parent) echo '{"code":0,"data":{"state":"SUCCESS","meta":{"embedding_task_id":"child"}}}' ;;
            */child) printf '{"code":0,"data":{"state":"%s","meta":{"stage":"child_done"}}}' "$child_state" ;;
          esac
        }
        sleep() { :; }
        poll_gateway_task http://localhost parent ingest 3
    """
    response = subprocess.run(
        ["bash", "-c", script, "test", state],
        cwd=Path(__file__).resolve().parents[1], text=True, capture_output=True,
    )
    assert "child_done" in response.stdout
    assert response.returncode == returncode


@pytest.mark.parametrize("mode", ["queued", "synchronous", "rebuild"])
def test_ingest_success_preserves_parse_timings_once_without_inventing_rebuild_timings(monkeypatch, mode):
    from application.rag.modules.monitor import request_metrics

    rows = []
    timings = {"text_extract_ms": 11, "chunking_ms": 2, "chunk_insert_ms": 0}
    monkeypatch.setattr(service, "parse_document_for_chunks", lambda **kw: {"timings_ms": timings})
    monkeypatch.setattr(service, "_get_document_or_raise", lambda _id: {"filename": "notes.md"})
    monkeypatch.setattr(service, "get_embedding_model_name", lambda: "fixture")
    monkeypatch.setattr(service, "list_chunks_by_doc_id", lambda *a, **kw: [
        {"id": 5, "content": "example", "tokens_est": 1},
    ])
    monkeypatch.setattr(service, "embed_documents", lambda texts: [[0, 1]])
    monkeypatch.setattr(service, "upsert_document_chunk_vectors", lambda **kw: {
        "index_type": "lancedb", "dimension": 2, "chunk_count": 1,
        "uri": "fixture", "table_name": "chunks",
    })
    for name in ("update_document_status", "update_chunks_index_status", "upsert_document_index", "emit_progress"):
        monkeypatch.setattr(service, name, lambda *a, **kw: None)
    monkeypatch.setattr(service, "record_request_metric", lambda **row: rows.append(row))
    monkeypatch.setattr(index_tasks, "_update_vector_index_job", lambda *a, **kw: None)
    if mode == "synchronous":
        result = service.run_ingest_for_document(7, "sync")
    else:
        task = index_tasks.build_embedding_task
        task.push_request(id="child")
        try:
            result = task.run(doc_id=7, parse_timings_ms=timings) if mode == "queued" else task.run(doc_id=7)
        finally:
            task.pop_request()

    assert len(rows) == 1 and rows[0]["status"] == "success"
    actual = result["timings_ms"]
    assert {"embedding_ms", "index_ms"} <= actual.keys()
    assert all(rows[0]["extra"][key] == value for key, value in actual.items())
    if mode == "rebuild":
        assert not timings.keys() & actual.keys()
    else:
        assert timings.items() <= actual.items()
    monkeypatch.setattr(request_metrics, "list_request_metrics", lambda **kw: rows)
    summary = request_metrics.summarize_request_metrics()
    assert summary["samples"]["ingest"] == 1
    assert summary["ingest"]["document_parse_ms"]["p50"] == (None if mode == "rebuild" else 11)
