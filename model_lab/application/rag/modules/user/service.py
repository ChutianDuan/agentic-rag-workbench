"""Public user records for the workbench. Memory stays in the session service."""

import pymysql

from application.rag.core.error_codes import ERR_DB_ERROR, ERR_INVALID_REQUEST, ERR_USER_NOT_FOUND
from application.rag.core.errors import AppError
from application.rag.modules.user import repo


def create_user(name: str) -> dict:
    try:
        return repo.create_user(name)
    except pymysql.MySQLError as exc:
        if exc.args and exc.args[0] == 1062:
            raise AppError(ERR_INVALID_REQUEST, "username already exists", http_status=409) from exc
        raise AppError(ERR_DB_ERROR, "user database unavailable") from exc


def get_user(user_id: int) -> dict:
    try:
        user = repo.get_user(user_id)
    except pymysql.MySQLError as exc:
        raise AppError(ERR_DB_ERROR, "user database unavailable") from exc
    if user is None:
        raise AppError(ERR_USER_NOT_FOUND, "user not found", http_status=404)
    return user


def get_latest_users(limit: int) -> list[dict]:
    try:
        return repo.get_latest_users(limit)
    except pymysql.MySQLError as exc:
        raise AppError(ERR_DB_ERROR, "user database unavailable") from exc
