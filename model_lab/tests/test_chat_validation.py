from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from application.rag.core.error_codes import (
    ERR_INVALID_REQUEST,
    ERR_MESSAGE_NOT_FOUND,
    ERR_SESSION_NOT_FOUND,
)
from application.rag.core.errors import AppError
from application.rag.modules.chat import validation
from application.rag.modules.sessions import service as sessions
from test_current_schema import database


def test_validate_chat_user_message_accepts_user_message(monkeypatch):
    monkeypatch.setattr(
        validation,
        "get_session_by_id",
        lambda session_id: {"session_id": session_id, "user_id": 1},
    )
    monkeypatch.setattr(
        validation,
        "get_message_by_id",
        lambda message_id: {
            "message_id": message_id,
            "session_id": 10,
            "role": "user",
            "content": "  hello  ",
            "status": "PENDING",
        },
    )

    session, message, question = validation.validate_chat_user_message(
        session_id=10,
        user_message_id=20,
    )

    assert session["session_id"] == 10
    assert message["message_id"] == 20
    assert question == "hello"


def test_validate_chat_user_message_rejects_missing_session(monkeypatch):
    monkeypatch.setattr(validation, "get_session_by_id", lambda session_id: None)
    monkeypatch.setattr(validation, "get_message_by_id", lambda message_id: None)

    with pytest.raises(AppError) as exc:
        validation.validate_chat_user_message(session_id=10, user_message_id=20)

    assert exc.value.code == ERR_SESSION_NOT_FOUND
    assert exc.value.http_status == 404


def test_validate_chat_user_message_rejects_missing_message(monkeypatch):
    monkeypatch.setattr(
        validation,
        "get_session_by_id",
        lambda session_id: {"session_id": session_id, "user_id": 1},
    )
    monkeypatch.setattr(validation, "get_message_by_id", lambda message_id: None)

    with pytest.raises(AppError) as exc:
        validation.validate_chat_user_message(session_id=10, user_message_id=20)

    assert exc.value.code == ERR_MESSAGE_NOT_FOUND
    assert exc.value.http_status == 404


def test_validate_chat_user_message_rejects_non_user_role(monkeypatch):
    monkeypatch.setattr(
        validation,
        "get_session_by_id",
        lambda session_id: {"session_id": session_id, "user_id": 1},
    )
    monkeypatch.setattr(
        validation,
        "get_message_by_id",
        lambda message_id: {
            "message_id": message_id,
            "session_id": 10,
            "role": "assistant",
            "content": "answer",
        },
    )

    with pytest.raises(AppError) as exc:
        validation.validate_chat_user_message(session_id=10, user_message_id=20)

    assert exc.value.code == ERR_INVALID_REQUEST
    assert "role" in exc.value.message


def test_validate_chat_user_message_rejects_cross_session_message(monkeypatch):
    monkeypatch.setattr(
        validation,
        "get_session_by_id",
        lambda session_id: {"session_id": session_id, "user_id": 1},
    )
    monkeypatch.setattr(
        validation,
        "get_message_by_id",
        lambda message_id: {
            "message_id": message_id,
            "session_id": 99,
            "role": "user",
            "content": "hello",
        },
    )

    with pytest.raises(AppError) as exc:
        validation.validate_chat_user_message(session_id=10, user_message_id=20)

    assert exc.value.code == ERR_INVALID_REQUEST
    assert "belong" in exc.value.message


def test_only_one_worker_can_claim_a_pending_turn(monkeypatch, database):
    database.executescript("""
        INSERT INTO sessions(id,user_id) VALUES(10,1);
        INSERT INTO messages(id,session_id,role,content,status) VALUES(20,10,'user','q','PENDING');
    """)
    both_read = Barrier(2)
    lookup = validation.get_message_by_id

    def read_pending(message_id):
        message = lookup(message_id)
        both_read.wait(timeout=3)
        return message

    def claim():
        try:
            return validation.claim_chat_user_message(10, 20)[1]
        except AppError as exc:
            return str(exc.http_status)

    monkeypatch.setattr(validation, "get_message_by_id", read_pending)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(claim) for _ in range(2)]
    assert sorted(result.result() for result in results) == ["409", "q"]
    assert lookup(20)["status"] == "PROCESSING"


@pytest.mark.parametrize("status", ["PROCESSING", "SUCCESS", "FAILURE"])
def test_user_message_cannot_be_reopened_or_overwritten_by_late_compensation(database, status):
    database.execute("INSERT INTO sessions(id,user_id) VALUES(10,1)")
    database.execute("INSERT INTO messages(id,session_id,role,content,status) VALUES(20,10,'user','q',?)", (status,))
    with pytest.raises(AppError) as error:
        validation.claim_chat_user_message(10, 20)
    assert error.value.http_status == 409
    for target in ("PENDING", "FAILURE"):
        if target != status:
            with pytest.raises(AppError) as conflict:
                sessions.update_session_message_status_service(10, 20, target)
            assert conflict.value.http_status == 409
    assert validation.get_message_by_id(20)["status"] == status


def test_gateway_can_mark_unclaimed_submission_failed_idempotently(database):
    database.executescript("""
        INSERT INTO sessions(id,user_id) VALUES(10,1);
        INSERT INTO messages(id,session_id,role,content,status) VALUES(20,10,'user','q','PENDING');
    """)
    for _ in range(2):
        assert sessions.update_session_message_status_service(10, 20, "FAILURE")["status"] == "FAILURE"
