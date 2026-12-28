from application.rag.infra.mysql import get_mysql_connection
from application.rag.shared.to_iso import _to_iso


def create_session(user_id, title):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO sessions (user_id, title)
                VALUES (%s, %s)
                """,
                (user_id, title),
            )
            session_id = cursor.lastrowid

            cursor.execute(
                """
                SELECT id, user_id, title, created_at
                FROM sessions
                WHERE id=%s
                """,
                (session_id,),
            )
            row = cursor.fetchone()
            row["session_id"] = row.pop("id")
            row["created_at"] = _to_iso(row["created_at"])
            return row
    finally:
        conn.close()


def get_session_by_id(session_id):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, user_id, title, summary, summary_message_id, created_at, updated_at
                FROM sessions
                WHERE id=%s
                """,
                (session_id,),
            )
            return cursor.fetchone()
    finally:
        conn.close()


def update_session_summary(session_id, summary, summary_message_id=None):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE sessions
                SET summary=%s, summary_message_id=COALESCE(%s, summary_message_id),
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=%s AND (%s IS NULL OR summary_message_id IS NULL OR summary_message_id < %s)
                """,
                (summary, summary_message_id, session_id, summary_message_id, summary_message_id),
            )
    finally:
        conn.close()


def list_sessions_by_user_id(user_id: int, limit: int) -> list[dict]:
    """Order by conversation activity, independent of background summary updates."""
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT s.id AS session_id, s.user_id, s.title, s.created_at,
                       COALESCE(MAX(m.created_at), s.created_at) AS updated_at,
                       COUNT(m.id) AS message_count
                FROM sessions s
                LEFT JOIN messages m ON m.session_id=s.id
                WHERE s.user_id=%s
                GROUP BY s.id, s.user_id, s.title, s.created_at
                ORDER BY updated_at DESC, s.id DESC
                LIMIT %s
                """,
                (user_id, limit),
            )
            rows = list(cursor.fetchall())
    finally:
        conn.close()
    for row in rows:
        row["created_at"] = _to_iso(row["created_at"])
        row["updated_at"] = _to_iso(row["updated_at"])
    return rows
