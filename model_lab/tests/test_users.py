import pymysql
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from application.rag.api.v1.routers.users_router import router
from application.rag.core.exception_handlers import register_exception_handlers
from application.rag.modules.user import repo


@pytest.fixture
def client():
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    with TestClient(app) as test_client:
        yield test_client


def test_only_public_user_fields_are_visible(client, monkeypatch):
    public = {"id": 32, "name": "Ada", "created_at": "2026-08-02T09:53:45"}
    monkeypatch.setattr(repo, "get_user", lambda user_id: {**public, "memory_summary": "private"} if user_id == 32 else None)
    assert client.get("/internal/users/32").json() == {"code": 0, "message": "ok", "data": public}
    missing = client.get("/internal/users/45")
    assert missing.status_code == 404
    assert missing.json() == {"code": 4006, "message": "user not found", "data": None}
    for value in ("0", "-1", "unknown", str(2**63)):
        assert client.get("/internal/users/" + value).status_code == 422


def test_normalized_username_and_conflict(client, monkeypatch):
    def insert(name):
        assert name == "Ada"
        raise pymysql.err.IntegrityError(1062, "database and table details")

    monkeypatch.setattr(repo, "create_user", insert)
    response = client.post("/internal/users", json={"name": " Ada "})
    assert response.status_code == 409
    assert response.json() == {"code": 4000, "message": "username already exists", "data": None}
    assert client.post("/internal/users", json={"name": "   "}).status_code == 422


def test_user_list_does_not_expose_storage_errors(client, monkeypatch):
    def unavailable(limit):
        raise pymysql.err.OperationalError(2003, "private MySQL endpoint")

    monkeypatch.setattr(repo, "get_latest_users", unavailable)
    response = client.get("/internal/users/latest")
    assert response.status_code == 500
    assert response.json() == {"code": 5001, "message": "user database unavailable", "data": None}
