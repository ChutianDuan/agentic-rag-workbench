"""Local HTTP and SQL checks for lost Celery publisher replies."""

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from application.rag.main import app
from application.rag.modules.chat import service as chat
from application.rag.modules.documents import service as documents
from application.rag.modules.tasks import repo, submission, service as tasks
from test_current_schema import database


client = TestClient(app)


@pytest.mark.parametrize("endpoint", ["jobs/ingest", "documents/web/ingest", "jobs/chat"])
@pytest.mark.parametrize("worker_state", ["PENDING", "STARTED", "SUCCESS", "FAILURE"])
def test_unconfirmed_submission_preserves_worker_and_entity(database, monkeypatch, endpoint, worker_state):
    delete = Mock()
    monkeypatch.setattr(documents, "delete_document", delete)
    monkeypatch.setattr(documents, "save_web_document", lambda **kwargs: {"doc_id": 7})
    if endpoint == "jobs/chat":
        database.execute("INSERT INTO sessions(id,user_id) VALUES (2,1)")
        database.execute(
            "INSERT INTO messages(id,session_id,role,content,status) VALUES (3,2,'user','hello','PENDING')"
        )
        task = chat.chat_task
        request = {"session_id": 2, "user_message_id": 3}
        details = {"message_id": 3}
    else:
        task = tasks.parse_document_task
        request = {"doc_id": 7} if endpoint == "jobs/ingest" else {"url": "https://example.com"}
        details = {"doc_id": 7, "rolled_back": False}

    def lose_reply(*, kwargs, task_id, retry):
        assert repo.get_task_by_celery_id(task_id)["state"] == "PENDING"
        if worker_state != "PENDING":
            repo.update_task_record(task_id, state=worker_state, progress=45, meta={"stage": "worker"})
        raise ConnectionError("private broker details")

    publish = Mock(side_effect=lose_reply)
    monkeypatch.setattr(task, "apply_async", publish)
    response = client.post(f"/internal/{endpoint}", json=request)
    publish.assert_called_once()
    assert publish.call_args.kwargs["retry"] is False
    delete.assert_not_called()
    task_id = publish.call_args.kwargs["task_id"]
    body = response.json()
    assert response.status_code == body["code"] == 502
    assert set(body) == {"code", "message", "data"} and "submission unconfirmed" in body["message"]
    assert "private broker details" not in response.text
    assert body["data"] == {**details, "task_id": task_id}
    row = repo.get_task_by_celery_id(task_id)
    assert row["state"] == worker_state and row["error"] is None
    if worker_state == "PENDING":
        assert row["progress"] == 0
        assert row["meta_json"]["stage"] == "submission_unconfirmed"
        if endpoint == "jobs/chat":
            assert request.items() <= row["meta_json"].items()
        else:
            assert row["meta_json"]["doc_id"] == 7
    else:
        assert row["progress"] == 45 and row["meta_json"] == {"stage": "worker"}


@pytest.mark.parametrize("operation", ["ingest", "chat"])
def test_record_failure_rejects_before_publish(monkeypatch, operation):
    publish = Mock()
    if operation == "ingest":
        service, task = tasks, tasks.parse_document_task
        request = details = {"doc_id": 7}
    else:
        service, task = chat, chat.chat_task
        monkeypatch.setattr(chat, "validate_chat_user_message", lambda **kwargs: ({}, {}, "hello"))
        request, details = {"session_id": 2, "user_message_id": 3}, {"message_id": 3}
    monkeypatch.setattr(service, "create_task_record", Mock(side_effect=RuntimeError("db failure")))
    monkeypatch.setattr(task, "apply_async", publish)
    response = client.post(f"/internal/jobs/{operation}", json=request)
    assert response.status_code == 500
    assert response.json() == {"code": 5007, "message": f"{operation} submission rejected", "data": details}
    publish.assert_not_called()


@pytest.mark.parametrize("rollback", [True, False])
def test_web_cleanup_only_before_dispatch(monkeypatch, rollback):
    delete = Mock(side_effect=None if rollback else OSError("cleanup failed"))
    publish = Mock()
    monkeypatch.setattr(documents, "save_web_document", lambda **kwargs: {"doc_id": 7})
    monkeypatch.setattr(documents, "delete_document", delete)
    monkeypatch.setattr(tasks, "create_task_record", Mock(side_effect=RuntimeError("db failure")))
    monkeypatch.setattr(tasks.parse_document_task, "apply_async", publish)
    response = client.post("/internal/documents/web/ingest", json={"url": "https://example.com"})
    assert response.status_code == 500
    assert response.json() == {
        "code": 5007, "message": "ingest submission rejected", "data": {"doc_id": 7, "rolled_back": rollback},
    }
    delete.assert_called_once_with(7)
    publish.assert_not_called()


def test_failed_diagnostic_write_keeps_original_task_id(database, monkeypatch):
    publish = Mock(side_effect=ConnectionError("lost reply"))
    monkeypatch.setattr(tasks.parse_document_task, "apply_async", publish)
    monkeypatch.setattr(submission, "mark_submission_unconfirmed", Mock(side_effect=RuntimeError("db failure")))
    response = client.post("/internal/jobs/ingest", json={"doc_id": 7})
    assert response.status_code == 502
    assert response.json()["data"]["task_id"] == publish.call_args.kwargs["task_id"]
