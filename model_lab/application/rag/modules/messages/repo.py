import json

from application.rag.infra.mysql import get_mysql_connection
from application.rag.shared.to_iso import _to_iso


def _decode_meta(value):
    if value in (None, ""):
        return {}
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value)
    except Exception:
        return {}


def _normalize_message_row(row):
    if not row:
        return None

    row["message_id"] = row.pop("id")
    row["created_at"] = _to_iso(row.get("created_at"))
    row["updated_at"] = _to_iso(row.get("updated_at"))
    row["meta"] = _decode_meta(row.pop("meta_json", None))
    return row


def _message_select_fields(table_alias=None) -> str:
    fields = ("id", "session_id", "role", "content", "status", "meta_json", "created_at", "updated_at")
    if table_alias:
        return ", ".join("{0}.{1}".format(table_alias, field) for field in fields)
    return ", ".join(fields)


def insert_message(cursor, session_id: int, role: str, content: str, status: str, meta: dict | None) -> dict:
    cursor.execute(
        """
        INSERT INTO messages (session_id, role, content, status, meta_json)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (
            session_id,
            role,
            content,
            status,
            json.dumps(meta or {}, ensure_ascii=False),
        ),
    )
    message_id = cursor.lastrowid

    cursor.execute(
        """
        SELECT {fields}
        FROM messages
        WHERE id=%s
        """.format(fields=_message_select_fields()),
        (message_id,),
    )
    return _normalize_message_row(cursor.fetchone())


def create_message(
    session_id: int, role: str, content: str, status: str = "SUCCESS", meta: dict | None = None,
) -> dict:
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            return insert_message(cursor, session_id, role, content, status, meta)
    finally:
        conn.close()


def list_messages_by_session_id(
    session_id: int, limit: int = 100, *,
    after_message_id: int | None = None, before_message_id: int | None = None,
) -> list[dict]:
    """Read the latest window before a turn, or page forward from a summary watermark."""
    latest = after_message_id is None
    filters = ["session_id=%s"]
    params = [session_id]
    if after_message_id is not None:
        filters.append("id>%s")
        params.append(after_message_id)
    if before_message_id is not None:
        filters.append("id<%s")
        params.append(before_message_id)
    params.append(limit)
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT {fields}
                FROM messages
                WHERE {where_clause}
                ORDER BY id {order}
                LIMIT %s
                """.format(
                    fields=_message_select_fields(),
                    where_clause=" AND ".join(filters),
                    order="DESC" if latest else "ASC",
                ),
                tuple(params),
            )
            rows = cursor.fetchall()
            chronological = reversed(rows) if latest else rows
            return [_normalize_message_row(row) for row in chronological]
    finally:
        conn.close()


def list_messages_by_user_id(
    user_id,
    limit=100,
    after_message_id=None,
    until_message_id=None,
):
    filters = ["s.user_id=%s"]
    params = [user_id]
    if after_message_id is not None:
        filters.append("m.id>%s")
        params.append(after_message_id)
    if until_message_id is not None:
        filters.append("m.id<=%s")
        params.append(until_message_id)
    params.append(limit)

    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT {fields}
                FROM messages m
                INNER JOIN sessions s ON s.id=m.session_id
                WHERE {where_clause}
                ORDER BY m.id ASC
                LIMIT %s
                """.format(
                    fields=_message_select_fields("m"),
                    where_clause=" AND ".join(filters),
                ),
                tuple(params),
            )
            rows = cursor.fetchall()
            return [_normalize_message_row(row) for row in rows]
    finally:
        conn.close()


def get_message_by_id(message_id):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT {fields}
                FROM messages
                WHERE id=%s
                """.format(fields=_message_select_fields()),
                (message_id,),
            )
            return _normalize_message_row(cursor.fetchone())
    finally:
        conn.close()


def update_message_status(message_id: int, status: str, *, expected_status: str | None = None) -> bool:
    """Guard competing workers with one conditional UPDATE."""
    sql = "UPDATE messages SET status=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s"
    params = [status, message_id]
    if expected_status is not None:
        sql += " AND status=%s"
        params.append(expected_status)
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, tuple(params))
            return cursor.rowcount == 1
    finally:
        conn.close()
