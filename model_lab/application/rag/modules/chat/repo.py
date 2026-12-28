from application.rag.core.error_codes import ERR_INVALID_REQUEST
from application.rag.core.errors import AppError
from application.rag.infra.mysql import get_mysql_connection
from application.rag.modules.messages.repo import insert_message
from application.rag.shared.to_iso import _to_iso


def _insert_citations(cursor, message_id: int, hits: list[dict]) -> int:
    if not hits:
        return 0
    sql = """
        INSERT INTO citations (
            message_id, doc_id, chunk_id, chunk_index, score, snippet
        ) VALUES (%s, %s, %s, %s, %s, %s)
    """
    data = []
    for item in hits:
        citation_score = item.get("rerank_score")
        if citation_score is None:
            citation_score = item.get("score")
        data.append(
            (
                message_id,
                item["doc_id"],
                item["chunk_id"],
                item["chunk_index"],
                float(citation_score or 0),
                item.get("snippet") or (item.get("content") or "")[:300],
            )
        )
    cursor.executemany(sql, data)
    return cursor.rowcount


def save_answer(
    session_id: int, content: str, meta: dict, citations: list[dict], *,
    user_message_id: int | None = None,
) -> dict:
    """Commit the answer, evidence and the claimed Chat message together."""
    conn = get_mysql_connection()
    try:
        conn.begin()
        with conn.cursor() as cursor:
            if user_message_id is not None:
                cursor.execute(
                    """
                    UPDATE messages SET status='SUCCESS', updated_at=CURRENT_TIMESTAMP
                    WHERE id=%s AND session_id=%s AND role='user' AND status='PROCESSING'
                    """,
                    (user_message_id, session_id),
                )
                if cursor.rowcount != 1:
                    raise AppError(ERR_INVALID_REQUEST, "user message is not processing", http_status=409)
            message = insert_message(cursor, session_id, "assistant", content, "SUCCESS", meta)
            _insert_citations(cursor, message["message_id"], citations)
        conn.commit()
        return message
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_citations_by_message_ids(message_ids, *, user_id: int):
    """Keep insertion order so [Chunk N] matches the context shown to the model."""
    if not message_ids:
        return {}

    placeholders = ",".join(["%s"] * len(message_ids))

    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT c.id, c.message_id, c.doc_id, c.chunk_id, c.chunk_index,
                       c.score, c.snippet, c.created_at
                FROM citations c
                INNER JOIN messages m ON m.id=c.message_id
                INNER JOIN sessions s ON s.id=m.session_id
                INNER JOIN documents d ON d.id=c.doc_id AND d.user_id=s.user_id
                INNER JOIN doc_chunks dc ON dc.id=c.chunk_id AND dc.doc_id=c.doc_id
                WHERE s.user_id=%s AND c.message_id IN ({placeholders})
                ORDER BY c.message_id ASC, c.id ASC
                """,
                (user_id, *message_ids),
            )
            rows = cursor.fetchall()

            grouped = {}
            for row in rows:
                citation = {
                    "citation_id": row["id"],
                    "doc_id": row["doc_id"],
                    "chunk_id": row["chunk_id"],
                    "chunk_index": row["chunk_index"],
                    "score": float(row["score"]) if row["score"] is not None else 0.0,
                    "snippet": row.get("snippet") or "",
                    "created_at": _to_iso(row["created_at"]),
                }
                grouped.setdefault(row["message_id"], []).append(citation)

            return grouped
    finally:
        conn.close()
