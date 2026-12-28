import json

from application.rag.infra.mysql import get_mysql_connection


_TASK_FIELDS = (
    "id, celery_task_id, type, entity_type, entity_id, state, progress, "
    "meta_json, error, created_at, updated_at"
)


def create_task_record(celery_task_id, task_type, entity_type, entity_id,
                       state, progress=0, meta=None, error=None):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO tasks (
                    celery_task_id, type, entity_type, entity_id,
                    state, progress, meta_json, error
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    celery_task_id,
                    task_type,
                    entity_type,
                    entity_id,
                    state,
                    progress,
                    json.dumps(meta or {}, ensure_ascii=False),
                    error,
                ),
            )
            return cursor.lastrowid
    finally:
        conn.close()


def mark_submission_unconfirmed(celery_task_id: str) -> None:
    """A worker may already have claimed the task before the publisher lost its receipt."""
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE tasks
                SET meta_json=JSON_SET(COALESCE(meta_json, '{}'), '$.stage', 'submission_unconfirmed')
                WHERE celery_task_id=%s AND state='PENDING'
                """,
                (celery_task_id,),
            )
    finally:
        conn.close()


def update_task_record(celery_task_id, state=None, progress=None, meta=None, error=None):
    conn = get_mysql_connection()
    try:
        fields = []
        params = []

        if state is not None:
            fields.append("state=%s")
            params.append(state)

        if progress is not None:
            fields.append("progress=%s")
            params.append(progress)

        if meta is not None:
            fields.append("meta_json=%s")
            params.append(json.dumps(meta, ensure_ascii=False))

        if error is not None:
            fields.append("error=%s")
            params.append(error)

        if not fields:
            return

        params.append(celery_task_id)

        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE tasks SET {0} WHERE celery_task_id=%s".format(", ".join(fields)),
                params,
            )
    finally:
        conn.close()


def _decode_task(row: dict | None) -> dict | None:
    if row and isinstance(row.get("meta_json"), (str, bytes)):
        try:
            row["meta_json"] = json.loads(row["meta_json"])
        except (ValueError, UnicodeError):
            row["meta_json"] = None
    return row


def get_task_by_celery_id(celery_task_id):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT {fields}
                FROM tasks
                WHERE celery_task_id=%s
                """.format(fields=_TASK_FIELDS),
                (celery_task_id,),
            )
            return _decode_task(cursor.fetchone())
    finally:
        conn.close()


def list_task_records(limit=20, state=None):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            condition = "WHERE state=%s" if state else ""
            cursor.execute(
                f"SELECT {_TASK_FIELDS} FROM tasks {condition} ORDER BY id DESC LIMIT %s",
                (state, limit) if state else (limit,),
            )

            return [_decode_task(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def list_task_records_by_entity(entity_type, entity_id, limit=20):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT {fields}
                FROM tasks
                WHERE entity_type=%s AND entity_id=%s
                ORDER BY id DESC
                LIMIT %s
                """.format(fields=_TASK_FIELDS),
                (entity_type, entity_id, limit),
            )

            return [_decode_task(row) for row in cursor.fetchall()]
    finally:
        conn.close()
