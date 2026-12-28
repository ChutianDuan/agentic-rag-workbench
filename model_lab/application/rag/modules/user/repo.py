from contextlib import closing

from application.rag.infra.mysql import get_mysql_connection
from application.rag.shared.to_iso import _to_iso


def _read_user(cursor, user_id: int) -> dict | None:
    cursor.execute("SELECT id, username AS name, created_at FROM user_account WHERE id=%s", (user_id,))
    row = cursor.fetchone()
    if row is not None:
        row["created_at"] = _to_iso(row["created_at"])
    return row


def create_user(name: str) -> dict:
    with closing(get_mysql_connection()) as conn, conn.cursor() as cursor:
        cursor.execute("INSERT INTO user_account (username) VALUES (%s)", (name,))
        row = _read_user(cursor, cursor.lastrowid)
        if row is None:
            raise RuntimeError("Created user could not be read")
        return row


def get_user(user_id: int) -> dict | None:
    with closing(get_mysql_connection()) as conn, conn.cursor() as cursor:
        return _read_user(cursor, user_id)


def get_latest_users(limit: int) -> list[dict]:
    with closing(get_mysql_connection()) as conn, conn.cursor() as cursor:
        cursor.execute(
            "SELECT id, username AS name, created_at FROM user_account ORDER BY created_at DESC, id DESC LIMIT %s",
            (limit,),
        )
        rows = list(cursor.fetchall())
    for row in rows:
        row["created_at"] = _to_iso(row["created_at"])
    return rows


def get_user_memory_by_id(user_id):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, memory_summary, memory_message_id, memory_updated_at
                FROM user_account
                WHERE id=%s
                """,
                (user_id,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            row["memory_updated_at"] = _to_iso(row["memory_updated_at"])
            return row
    finally:
        conn.close()


def update_user_memory(user_id, memory_summary, memory_message_id=None):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE user_account
                SET memory_summary=%s, memory_message_id=COALESCE(%s, memory_message_id),
                    memory_updated_at=CURRENT_TIMESTAMP
                WHERE id=%s AND (%s IS NULL OR memory_message_id IS NULL OR memory_message_id < %s)
                """,
                (memory_summary, memory_message_id, user_id, memory_message_id, memory_message_id),
            )
    finally:
        conn.close()
