"""Exercise repository SQL against isolated current-schema tables."""

import sqlite3
from contextlib import closing, contextmanager
from threading import Lock
from unittest.mock import MagicMock

import pytest

from application.rag.core.errors import AppError
from application.rag.infra import mysql
from application.rag.modules.chat import repo as chat
from application.rag.modules.documents import repo as documents
from application.rag.modules.messages import repo as messages
from application.rag.modules.retrieval import maintenance_repo
from application.rag.modules.sessions import repo as sessions
from application.rag.modules.tasks import repo as tasks
from application.rag.modules.user import repo as users


@pytest.fixture
def database(monkeypatch):
    # SQLite accepts the same selects and guarded updates, with '?' placeholders.
    class Cursor(sqlite3.Cursor):
        def execute(self, sql, params=()):
            return super().execute(sql.replace("%s", "?"), params)

        def executemany(self, sql, params):
            return super().executemany(sql.replace("%s", "?"), params)

    with closing(sqlite3.connect(":memory:", check_same_thread=False)) as db:
        db.row_factory = lambda cursor, row: dict(zip((col[0] for col in cursor.description), row))
        db.executescript("""
            CREATE TABLE documents (id INTEGER PRIMARY KEY, user_id, filename, mime, sha256,
                size_bytes, storage_path, status, index_status DEFAULT 'not_indexed',
                error_message, created_at, updated_at);
            CREATE TABLE document_indexes (doc_id INTEGER PRIMARY KEY, index_type, embedding_model,
                dimension, index_path, mapping_path, chunk_count, status, created_at, updated_at);
            CREATE TABLE doc_chunks (id INTEGER PRIMARY KEY, doc_id, chunk_index, text,
                tokens_est, created_at, embedding_status DEFAULT 'pending', vector_index_status DEFAULT 'pending');
            CREATE TABLE sessions (id INTEGER PRIMARY KEY, user_id, title, created_at,
                updated_at, summary, summary_message_id);
            CREATE TABLE user_account (id INTEGER PRIMARY KEY, username, created_at,
                memory_summary, memory_message_id, memory_updated_at);
            CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id, role, content,
                status, meta_json, created_at, updated_at);
            CREATE TABLE citations (id INTEGER PRIMARY KEY, message_id, doc_id, chunk_id,
                chunk_index, score, snippet, created_at);
            CREATE TABLE tasks (id INTEGER PRIMARY KEY, celery_task_id, type, entity_type,
                entity_id, state, progress, meta_json, error, created_at, updated_at);
        """)
        # Agent requests share this test database across worker threads.
        lock = Lock()

        @contextmanager
        def open_cursor():
            with lock, closing(db.cursor(factory=Cursor)) as cursor:
                yield cursor

        connection = MagicMock()
        connection.cursor.side_effect = open_cursor
        for repo in (chat, documents, messages, maintenance_repo, sessions, tasks, users):
            monkeypatch.setattr(repo, "get_mysql_connection", lambda: connection)
        monkeypatch.setattr(mysql.pymysql, "connect", lambda **kw: pytest.fail("unexpected MySQL connection"))
        yield db


def test_stale_index_metadata_cannot_override_document_status(database):
    from application.rag.modules.retrieval import service as retrieval

    doc_id = documents.create_document_record(7, "paper", "pdf", "sha", 42, "paper.pdf", "uploaded")
    assert documents.get_document_by_id(doc_id)["index_status"] == "not_indexed"
    database.execute(
        "INSERT INTO document_indexes(doc_id,index_type,embedding_model,dimension,status) "
        "VALUES (?, 'lancedb', 'model', 896, 'READY')", (doc_id,)
    )
    documents.update_document_index_status(doc_id, "indexed")
    assert documents.list_ready_document_ids(7, "model") == [doc_id]
    assert documents.list_ready_document_ids(7, "other") == []
    assert documents.list_ready_document_ids(8, "model") == []
    assert retrieval._load_ready_index_meta(doc_id, "model")["dimension"] == 896
    with pytest.raises(AppError, match="embedding mismatch"):
        retrieval._load_ready_index_meta(doc_id, "other")
    documents.update_document_status(doc_id, "failed", "rebuild failed", index_status="failed")
    assert documents.list_ready_document_ids(7, "model") == []
    assert documents.list_documents(7, "indexed") == []
    with pytest.raises(AppError, match="not ready") as error:
        retrieval._load_ready_index_meta(doc_id, "model")
    assert error.value.http_status == 409
    database.execute("DROP TABLE document_indexes")
    [row] = documents.list_documents(7)
    assert row["index_status"] == "failed"
    assert row["error_message"] == "rebuild failed"
    assert row["chunk_count"] == 0
    assert "updated_at" in row


def test_query_dimension_checked_before_lancedb(database, monkeypatch):
    from application.rag.modules.retrieval import service as retrieval

    database.execute("INSERT INTO documents(id,index_status) VALUES (1,'indexed'), (2,'indexed')")
    database.executemany(
        "INSERT INTO document_indexes(doc_id,index_type,embedding_model,dimension,status) "
        "VALUES (?, 'lancedb', 'model', ?, 'READY')", [(1, 2), (2, 3)]
    )
    monkeypatch.setattr(retrieval, "get_embedding_model_name", lambda: "model")
    monkeypatch.setattr(retrieval, "embed_query", lambda _: [1, 0])
    monkeypatch.setattr(retrieval, "search_lancedb_index", lambda **kw: pytest.fail("mixed dimensions"))
    with pytest.raises(AppError, match="dimension mismatch") as error:
        retrieval.search_in_documents("q", doc_ids=[1, 2], track_metric=False)
    assert error.value.http_status == 409


def test_mysql_index_upsert_records_the_entire_index_identity(monkeypatch):
    connection = MagicMock()
    monkeypatch.setattr(documents, "get_mysql_connection", lambda: connection)
    documents.upsert_document_index(7, "lancedb", "model", 896, "", "", 42)
    cursor = connection.cursor.return_value.__enter__.return_value
    sql, params = cursor.execute.call_args.args
    assert params == (7, "lancedb", "model", 896, "", "", 42, "READY")
    assert sql.count("%s") == len(params)
    assert "ON DUPLICATE KEY UPDATE" in sql
    assert "updated_at=CURRENT_TIMESTAMP" in sql
    assert "embedding_model=VALUES(embedding_model)" in sql
    assert "dimension=VALUES(dimension)" in sql
    connection.close.assert_called_once()


def test_chunk_updates_and_consistent_status_counts(database):
    assert documents.bulk_insert_chunks(2, ["one", "two", "three"]) == 3
    chunks = documents.list_chunks_by_doc_id(2)
    assert [row["embedding_status"] for row in chunks] == ["pending"] * 3
    assert documents.update_chunks_index_status(2, [1, 2], embedding_status="embedded") == 2
    assert documents.update_chunks_index_status(2, [1], vector_index_status="indexed") == 1
    assert documents.update_chunks_index_status(2, [], embedding_status="failed") == 0
    assert documents.update_chunks_index_status(2, [0, -1], embedding_status="failed") == 0
    [first] = documents.list_chunks_by_ids([1, 1])
    assert (first["content"], first["vector_index_status"]) == ("one", "indexed")
    assert maintenance_repo.get_document_chunk_stats(2) == {
        "chunk_count": 3,
        "embedding_status_counts": {"pending": 1, "embedded": 2},
        "vector_index_status_counts": {"pending": 2, "indexed": 1},
    }
    assert documents.update_chunks_index_status(2, embedding_status="failed") == 3
    assert maintenance_repo.get_document_chunk_stats(10)["chunk_count"] == 0


def test_public_user_lookup_tie_breaks_on_id_and_excludes_memory(database):
    first = users.create_user("first")
    second = users.create_user("second")
    users.update_user_memory(first["id"], "private", 2)
    assert users.get_user(first["id"]) == first
    assert set(first) == {"id", "name", "created_at"}
    assert users.get_latest_users(2) == [second, first]
    assert users.get_user(99) is None


def test_memory_watermarks_reject_out_of_order_updates(database):
    users.create_user("reader")
    sessions.create_session(1, "test")
    for label, through in (("initial", 5), ("latest", 12), ("older", 7), ("duplicate", 12)):
        sessions.update_session_summary(1, label, through)
        users.update_user_memory(1, label, through)
    session = sessions.get_session_by_id(1)
    user = users.get_user_memory_by_id(1)
    assert (session["summary"], session["summary_message_id"]) == ("latest", 12)
    assert (user["memory_summary"], user["memory_message_id"]) == ("latest", 12)
    assert session["updated_at"] and user["memory_updated_at"]
    sessions.update_session_summary(1, "manual")
    users.update_user_memory(1, "manual")
    assert sessions.get_session_by_id(1)["summary_message_id"] == 12
    assert users.get_user_memory_by_id(1)["memory_message_id"] == 12


def test_updated_at_and_metadata_on_tasks_and_messages(database):
    sessions.create_session(7, "test")
    message = messages.create_message(1, "assistant", "ok", meta={"source": "test"})
    messages.update_message_status(message["message_id"], "SUCCESS")
    [row] = messages.list_messages_by_user_id(7)
    assert row["updated_at"] and row["meta"] == {"source": "test"}
    tasks.create_task_record("job", "ingest", "document", 2, "PENDING", meta={"doc_id": 2})
    tasks.update_task_record("job", state="SUCCESS", progress=100)
    row = tasks.get_task_by_celery_id("job")
    assert "updated_at" in row
    assert row["meta_json"] == {"doc_id": 2}
    assert tasks.list_task_records(state="SUCCESS") == [row]
    assert tasks.list_task_records_by_entity("document", 2) == [row]
    assert tasks.list_task_records() == [row]
