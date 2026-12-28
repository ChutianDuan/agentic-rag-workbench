import sqlite3
from unittest.mock import MagicMock

import pytest

from application.rag.core.errors import AppError
from application.rag.modules.chat import repo
from test_current_schema import database


@pytest.mark.parametrize("fail", [False, True])
def test_answer_and_evidence_share_one_transaction(monkeypatch, fail):
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.lastrowid = 19
    cursor.fetchone.return_value = {"id": 19, "content": "answer"}
    cursor.executemany.side_effect = RuntimeError("citation failed") if fail else None
    monkeypatch.setattr(repo, "get_mysql_connection", lambda: conn)
    citations = [{"doc_id": 4, "chunk_id": 8, "chunk_index": 0, "score": 0.9}]
    if fail:
        with pytest.raises(RuntimeError, match="citation failed"):
            repo.save_answer(7, "answer", {}, citations)
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()
    else:
        answer = repo.save_answer(7, "answer", {}, citations)
        assert answer["message_id"] == 19
        conn.commit.assert_called_once()
        conn.rollback.assert_not_called()
    conn.begin.assert_called_once()
    conn.close.assert_called_once()
    assert "INSERT INTO messages" in cursor.execute.call_args_list[0].args[0]
    assert cursor.executemany.call_args.args[1] == [(19, 4, 8, 0, 0.9, "")]


@pytest.fixture
def history_db(database):
    database.executescript(
        """
        INSERT INTO sessions(id, user_id) VALUES(1, 7);
        INSERT INTO documents(id, user_id) VALUES(1, 7), (2, 7);
        INSERT INTO doc_chunks(id, doc_id) VALUES(3, 1), (4, 2);
        """
    )
    return database


@pytest.mark.parametrize("fail", [False, True])
def test_chat_user_status_and_evidence_commit_or_roll_back_together(history_db, fail):
    history_db.execute(
        "INSERT INTO messages(id,session_id,role,status) VALUES(9,1,'user','PROCESSING')"
    )
    history_db.commit()
    connection = repo.get_mysql_connection()
    connection.begin.side_effect = lambda: history_db.execute("BEGIN")
    connection.commit.side_effect = history_db.commit
    connection.rollback.side_effect = history_db.rollback
    evidence = [{"doc_id": 1, "chunk_id": 3, "chunk_index": 0}]
    if fail:
        history_db.execute("""
            CREATE TRIGGER reject_evidence BEFORE INSERT ON citations
            BEGIN SELECT RAISE(ABORT, 'citation rejected'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="citation rejected"):
            repo.save_answer(1, "answer", {}, evidence, user_message_id=9)
    else:
        repo.save_answer(1, "answer", {}, evidence, user_message_id=9)
    assert history_db.execute("SELECT status FROM messages WHERE id=9").fetchone()["status"] == (
        "PROCESSING" if fail else "SUCCESS"
    )
    assert len(history_db.execute("SELECT id FROM messages WHERE role='assistant'").fetchall()) == int(not fail)
    assert len(history_db.execute("SELECT id FROM citations").fetchall()) == int(not fail)


def test_answer_is_not_inserted_if_the_claim_is_already_closed(history_db):
    history_db.execute("INSERT INTO messages(id,session_id,role,status) VALUES(9,1,'user','SUCCESS')")
    with pytest.raises(AppError, match="not processing"):
        repo.save_answer(1, "late answer", {}, [], user_message_id=9)
    assert history_db.execute("SELECT id FROM messages").fetchall() == [{"id": 9}]


def test_history_uses_evidence_order_even_when_scores_are_not_descending(history_db):
    history_db.execute("INSERT INTO messages(id, session_id, role) VALUES(9, 1, 'assistant')")
    history_db.executemany(
        "INSERT INTO citations(message_id,doc_id,chunk_id,chunk_index,score) VALUES(9,?,?,?,?)",
        [(1, 3, 2, 0.1), (2, 4, 0, 0.9)],
    )

    rows = repo.list_citations_by_message_ids([9], user_id=7)
    assert [item["chunk_id"] for item in rows[9]] == [3, 4]


def test_history_reads_newest_window_and_summary_continues_after_watermark(monkeypatch, history_db):
    from application.rag.agent.memory import session as memory, updates
    from application.rag.modules.sessions import service as sessions

    history_db.executemany(
        "INSERT INTO messages(id, session_id, role, content, status) VALUES(?, 1, ?, ?, 'SUCCESS')",
        [(i, "user" if i % 2 else "assistant", f"msg{i}") for i in range(1, 1022)],
    )
    session = {"session_id": 1, "summary": "old", "summary_message_id": 500}
    monkeypatch.setattr(sessions, "get_session_by_id", lambda sid: {**session, "user_id": 7})
    rows = sessions.list_messages_service(1)["items"]
    assert [row["message_id"] for row in rows] == list(range(922, 1022))

    monkeypatch.setattr(memory, "get_session_by_id", lambda sid: session)
    queued = []
    monkeypatch.setattr(updates, "enqueue_session_summary_update", queued.append)
    snapshot = memory.load_session_memory(1, current_user_message_id=1021)
    assert [row["content"] for row in snapshot.recent_messages] == [f"msg{i}" for i in range(1013, 1021)]

    generate = MagicMock(return_value={"answer": "new summary"})
    monkeypatch.setattr(memory.llm_service, "generate_from_messages", generate)
    monkeypatch.setattr(memory, "update_session_summary", MagicMock())
    result = updates.run_session_summary_update(**queued[0].model_dump())
    assert result["updated"] and 500 < result["summary_message_id"] < 1013
    prompt = generate.call_args.args[0][1]["content"]
    assert "msg501" in prompt and "msg500" not in prompt and "msg1013" not in prompt
