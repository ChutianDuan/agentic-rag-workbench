import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from application.rag.api.v1.routers.session_router import router
from application.rag.core.exception_handlers import register_exception_handlers
from application.rag.modules.sessions import repo


class _Cursor(sqlite3.Cursor):
    """Run the repository query in memory with MySQL parameter placeholders."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def execute(self, sql, params):
        return super().execute(sql.replace("%s", "?"), params)


class _Connection(sqlite3.Connection):
    def cursor(self):
        return super().cursor(factory=_Cursor)


def _session_db():
    db = sqlite3.connect(":memory:", factory=_Connection)
    db.row_factory = lambda cursor, row: dict(zip((field[0] for field in cursor.description), row))
    db.executescript("""
        CREATE TABLE sessions (id INTEGER, user_id INTEGER, title TEXT, created_at TEXT, updated_at TEXT);
        CREATE TABLE messages (id INTEGER, session_id INTEGER, created_at TEXT, updated_at TEXT);
        INSERT INTO sessions VALUES
            (1, 7, 'Active', '2026-01-01T00:00:00', '2026-01-01T00:00:00'),
            (2, 7, 'Empty', '2026-01-02T00:00:00', '2026-01-02T00:00:00'),
            (3, 7, 'Also empty', '2026-01-02T00:00:00', '2026-02-01T00:00:00'),
            (4, 8, 'Other user', '2026-01-04T00:00:00', '2026-01-04T00:00:00');
        INSERT INTO messages VALUES
            (10, 1, '2026-01-01T00:10:00', '2026-02-05T00:00:00'),
            (11, 1, '2026-01-03T00:00:00', '2026-01-03T00:00:00');
    """)
    db.executemany(
        "INSERT INTO sessions VALUES (?, 10, 'Empty', '2026-01-01T00:00:00', '2026-01-01T00:00:00')",
        [(session_id,) for session_id in range(100, 160)],
    )
    return db


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(repo, "get_mysql_connection", _session_db)
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    with TestClient(app) as test_client:
        yield test_client


def test_recent_sessions_use_last_message_or_creation_time(client):
    result = client.get("/internal/sessions?user_id=7").json()
    assert result["code"] == 0 and result["message"] == "ok"
    items = result["data"]["items"]
    assert [row["session_id"] for row in items] == [1, 3, 2]
    assert items[0] == {
        "session_id": 1, "user_id": 7, "title": "Active", "message_count": 2,
        "created_at": "2026-01-01T00:00:00", "updated_at": "2026-01-03T00:00:00",
    }
    assert items[1]["message_count"] == 0 and items[1]["updated_at"] == items[1]["created_at"]
    assert client.get("/internal/sessions?user_id=7&limit=1").json()["data"]["items"] == items[:1]
    assert client.get("/internal/sessions?user_id=9&limit=100").json()["data"] == {"items": []}


def test_recent_sessions_default_limit(client):
    recent = client.get("/internal/sessions?user_id=10").json()["data"]["items"]
    assert [item["session_id"] for item in recent] == list(range(159, 109, -1))
    assert len(client.get("/internal/sessions?user_id=10&limit=100").json()["data"]["items"]) == 60


@pytest.mark.parametrize("query", [
    "", "user_id=0", "user_id=-1", "user_id=1x", "user_id=9223372036854775808",
    "user_id=7&limit=", "user_id=7&limit=0", "user_id=7&limit=101", "user_id=7&limit=2.5",
])
def test_recent_sessions_validate_query_before_lookup(client, query):
    response = client.get("/internal/sessions?" + query)
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == 4000 and body["message"] and body["data"]["errors"]
