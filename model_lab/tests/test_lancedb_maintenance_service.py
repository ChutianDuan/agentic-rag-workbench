import sys
import types

import pytest

from application.rag.core.error_codes import TaskState
from application.rag.core.errors import AppError
from application.rag.modules.retrieval import lancedb_service
from application.rag.modules.tasks import repo
from application.rag.tasks.index_tasks import build_embedding_task
from test_current_schema import database


def test_submit_lancedb_document_rebuild_records_and_queues_task(monkeypatch):
    calls = []

    class FakeTask:
        @staticmethod
        def apply_async(kwargs, task_id, retry):
            assert retry is False
            calls.append({"kwargs": kwargs, "task_id": task_id})

    fake_index_tasks = types.ModuleType("application.rag.tasks.index_tasks")
    fake_index_tasks.build_embedding_task = FakeTask
    monkeypatch.setitem(sys.modules, "application.rag.tasks.index_tasks", fake_index_tasks)

    monkeypatch.setattr(
        lancedb_service,
        "get_document_by_id",
        lambda doc_id: {"id": doc_id, "filename": "note.md"},
    )
    monkeypatch.setattr(
        lancedb_service,
        "get_document_chunk_stats",
        lambda doc_id: {"chunk_count": 3},
    )
    monkeypatch.setattr(lancedb_service, "create_task_record", lambda **kwargs: 11)
    monkeypatch.setattr(lancedb_service, "create_vector_index_job", lambda **kwargs: 22)

    result = lancedb_service.submit_lancedb_document_rebuild(doc_id=7)

    assert result["db_task_id"] == 11
    assert result["vector_job_id"] == 22
    assert result["state"] == TaskState.PENDING
    assert result["doc_id"] == 7
    assert result["chunk_count"] == 3
    assert calls == [{"kwargs": {"doc_id": 7}, "task_id": result["task_id"]}]


def test_rebuild_lost_reply_preserves_running_vector_job(database, monkeypatch):
    database.executescript("""
        CREATE TABLE vector_index_jobs (id INTEGER PRIMARY KEY, doc_id, celery_task_id, provider,
            status, chunk_count, meta_json, error_message);
        INSERT INTO documents(id) VALUES (7);
        INSERT INTO doc_chunks(doc_id,text) VALUES (7,'sample');
    """)

    def publish(*, kwargs, task_id, retry):
        database.execute("UPDATE vector_index_jobs SET status='indexing' WHERE celery_task_id=?", (task_id,))
        repo.update_task_record(task_id, state="STARTED", progress=10, meta={"stage": "worker"})
        raise TimeoutError("lost reply")

    monkeypatch.setattr(build_embedding_task, "apply_async", publish)
    with pytest.raises(AppError, match="submission unconfirmed") as error:
        lancedb_service.submit_lancedb_document_rebuild(7)
    assert error.value.http_status == 502 and error.value.data["doc_id"] == 7
    row = repo.get_task_by_celery_id(error.value.data["task_id"])
    assert row["state"] == "STARTED" and row["meta_json"] == {"stage": "worker"}
    assert database.execute("SELECT status FROM vector_index_jobs").fetchone()["status"] == "indexing"
