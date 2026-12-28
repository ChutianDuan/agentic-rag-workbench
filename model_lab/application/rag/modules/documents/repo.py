from typing import Iterable

from application.rag.infra.mysql import get_mysql_connection
from application.rag.modules.documents.schemas import (
    ChunkEmbeddingStatus,
    ChunkVectorIndexStatus,
    DocumentIndexStatus,
    DocumentState,
)


_CHUNK_FIELDS = (
    "id, doc_id, chunk_index, text AS content, tokens_est, created_at, "
    "embedding_status, vector_index_status"
)


def create_document_record(user_id, filename, mime, sha256, size_bytes, storage_path, status):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO documents (
                    user_id, filename, mime, sha256, size_bytes, storage_path, status, index_status
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (user_id, filename, mime, sha256, size_bytes, storage_path, status, DocumentIndexStatus.NOT_INDEXED),
            )
            return cursor.lastrowid
    finally:
        conn.close()


def get_document_by_id(doc_id, *, user_id: int | None = None):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, user_id, filename, mime, sha256, size_bytes, storage_path,
                       status, index_status, error_message, created_at, updated_at
                FROM documents
                WHERE id=%s AND (%s IS NULL OR user_id=%s)
                """,
                (doc_id, user_id, user_id),
            )
            return cursor.fetchone()
    finally:
        conn.close()


def documents_belong_to_user(user_id: int, doc_ids: list[int]) -> bool:
    if not doc_ids:
        return False
    placeholders = ", ".join(["%s"] * len(doc_ids))
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) AS owned_count FROM documents WHERE user_id=%s AND id IN ({placeholders})",
                (user_id, *doc_ids),
            )
            return cursor.fetchone()["owned_count"] == len(doc_ids)
    finally:
        conn.close()


def list_documents(user_id=None, status=None, limit=100):
    conditions = []
    params = []
    if user_id is not None:
        conditions.append("d.user_id=%s")
        params.append(user_id)
    if status:
        status = str(status).strip().lower()
        if status == DocumentState.FAILED:
            conditions.append("(d.status=%s OR d.index_status=%s)")
            params.extend((DocumentState.FAILED, DocumentIndexStatus.FAILED))
        elif status in (
            DocumentIndexStatus.NOT_INDEXED, DocumentIndexStatus.PARSING, DocumentIndexStatus.PARSED,
            DocumentIndexStatus.INDEXING, DocumentIndexStatus.INDEXED,
        ):
            conditions.append("d.index_status=%s")
            params.append(status)
        else:
            conditions.append("d.status=%s")
            params.append(status)

    where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""
    params.append(max(1, int(limit or 100)))
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT d.id, d.user_id, d.filename, d.mime, d.sha256, d.size_bytes,
                       d.storage_path, d.status, d.index_status, d.error_message,
                       d.created_at, d.updated_at,
                       (SELECT COUNT(*) FROM doc_chunks c WHERE c.doc_id=d.id) AS chunk_count
                FROM documents d
                {where_clause}
                ORDER BY d.created_at DESC, d.id DESC
                LIMIT %s
                """,
                tuple(params),
            )
            return cursor.fetchall()
    finally:
        conn.close()


def list_ready_document_ids(user_id=None, embedding_model=None, limit=1000):
    conditions = ["d.index_status=%s", "di.index_type='lancedb'"]
    params = [DocumentIndexStatus.INDEXED]
    if user_id is not None:
        conditions.append("d.user_id=%s")
        params.append(user_id)
    if embedding_model:
        conditions.append("di.embedding_model=%s")
        params.append(embedding_model)
    params.append(max(1, int(limit or 1000)))

    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT d.id
                FROM documents d
                INNER JOIN document_indexes di ON di.doc_id=d.id
                WHERE {" AND ".join(conditions)}
                ORDER BY d.created_at DESC, d.id DESC
                LIMIT %s
                """,
                tuple(params),
            )
            return [row["id"] for row in cursor.fetchall()]
    finally:
        conn.close()


def update_document_status(doc_id, status, error_message=None, index_status=None):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE documents
                SET status=%s, error_message=%s, index_status=COALESCE(%s, index_status)
                WHERE id=%s
                """,
                (status, error_message, index_status, doc_id),
            )
    finally:
        conn.close()


def update_document_index_status(doc_id, index_status, error_message=None):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE documents
                SET index_status=%s, error_message=%s
                WHERE id=%s
                """,
                (index_status, error_message, doc_id),
            )
            return cursor.rowcount
    finally:
        conn.close()


def upsert_document_index(
        doc_id,
        index_type,
        embedding_model,
        dimension,
        index_path,
        mapping_path,
        chunk_count,
        status: str = "READY",
):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO document_indexes (
                    doc_id, index_type, embedding_model, dimension,
                    index_path, mapping_path, chunk_count, status
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    index_type=VALUES(index_type),
                    embedding_model=VALUES(embedding_model),
                    dimension=VALUES(dimension),
                    index_path=VALUES(index_path),
                    mapping_path=VALUES(mapping_path),
                    chunk_count=VALUES(chunk_count),
                    status=VALUES(status),
                    updated_at=CURRENT_TIMESTAMP
                """,
                (
                    doc_id,
                    index_type,
                    embedding_model,
                    dimension,
                    index_path,
                    mapping_path,
                    chunk_count,
                    status,
                ),
            )
    finally:
        conn.close()


def get_document_index_by_doc_id(doc_id, *, user_id: int | None = None):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT di.doc_id, di.index_type, di.embedding_model, di.dimension,
                       di.index_path, di.mapping_path, di.chunk_count, di.status,
                       di.created_at, di.updated_at, d.index_status
                FROM document_indexes di
                INNER JOIN documents d ON d.id=di.doc_id
                WHERE di.doc_id=%s AND (%s IS NULL OR d.user_id=%s)
                """,
                (doc_id, user_id, user_id),
            )
            return cursor.fetchone()
    finally:
        conn.close()


def delete_document_by_id(doc_id):
    conn = get_mysql_connection()
    try:
        conn.begin()
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM citations WHERE doc_id=%s",
                (doc_id,),
            )
            deleted_citations = cursor.rowcount

            cursor.execute(
                "DELETE FROM document_indexes WHERE doc_id=%s",
                (doc_id,),
            )
            deleted_indexes = cursor.rowcount

            cursor.execute(
                "DELETE FROM doc_chunks WHERE doc_id=%s",
                (doc_id,),
            )
            deleted_chunks = cursor.rowcount

            cursor.execute(
                "DELETE FROM documents WHERE id=%s",
                (doc_id,),
            )
            deleted_documents = cursor.rowcount

        conn.commit()
        return {
            "deleted_documents": deleted_documents,
            "deleted_indexes": deleted_indexes,
            "deleted_chunks": deleted_chunks,
            "deleted_citations": deleted_citations,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _estimate_tokens(text):
    text = (text or "").strip()
    if not text:
        return 0

    word_count = len(text.split())
    if word_count > 1:
        return word_count

    return len(text)


def delete_chunks_by_doc_id(doc_id):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM doc_chunks WHERE doc_id=%s",
                (doc_id,),
            )
            return cursor.rowcount
    finally:
        conn.close()


def bulk_insert_chunks(doc_id, chunks):
    if not chunks:
        return 0

    rows = [
        (doc_id, idx, text, _estimate_tokens(text), ChunkEmbeddingStatus.PENDING, ChunkVectorIndexStatus.PENDING)
        for idx, text in enumerate(chunks)
    ]
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO doc_chunks (
                    doc_id, chunk_index, text, tokens_est, embedding_status, vector_index_status
                ) VALUES (%s, %s, %s, %s, %s, %s)
                """,
                rows,
            )
            return cursor.rowcount
    finally:
        conn.close()


def list_chunks_by_doc_id(doc_id, limit=200):
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            sql = """
                SELECT
                    {fields}
                FROM doc_chunks
                WHERE doc_id=%s
                ORDER BY chunk_index ASC
            """.format(fields=_CHUNK_FIELDS)
            params = [doc_id]
            if limit is not None:
                sql += " LIMIT %s"
                params.append(limit)

            cursor.execute(sql, tuple(params))
            return cursor.fetchall()
    finally:
        conn.close()


def _unique_chunk_ids(chunk_ids: Iterable[int]) -> list[int]:
    normalized_ids = []
    seen = set()
    for value in chunk_ids or []:
        try:
            chunk_id = int(value)
        except (TypeError, ValueError):
            continue
        if chunk_id <= 0 or chunk_id in seen:
            continue
        seen.add(chunk_id)
        normalized_ids.append(chunk_id)
    return normalized_ids


def list_chunks_by_ids(chunk_ids: Iterable[int], *, doc_ids: list[int] | None = None):
    normalized_ids = _unique_chunk_ids(chunk_ids)
    if not normalized_ids or (doc_ids is not None and not doc_ids):
        return []

    placeholders = ", ".join(["%s"] * len(normalized_ids))
    conditions = f"id IN ({placeholders})"
    if doc_ids is not None:
        conditions += " AND doc_id IN ({})".format(", ".join(["%s"] * len(doc_ids)))
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT {_CHUNK_FIELDS} FROM doc_chunks WHERE {conditions}",
                (*normalized_ids, *(doc_ids or [])),
            )
            return cursor.fetchall()
    finally:
        conn.close()


def update_chunks_index_status(
    doc_id,
    chunk_ids=None,
    embedding_status=None,
    vector_index_status=None,
):
    fields = []
    params = []
    if embedding_status is not None:
        fields.append("embedding_status=%s")
        params.append(embedding_status)
    if vector_index_status is not None:
        fields.append("vector_index_status=%s")
        params.append(vector_index_status)
    if not fields:
        return 0

    conditions = ["doc_id=%s"]
    params.append(doc_id)
    if chunk_ids is not None:
        normalized_chunk_ids = _unique_chunk_ids(chunk_ids)
        if not normalized_chunk_ids:
            return 0
        conditions.append("id IN ({0})".format(", ".join(["%s"] * len(normalized_chunk_ids))))
        params.extend(normalized_chunk_ids)

    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE doc_chunks SET {fields} WHERE {conditions}".format(
                    fields=", ".join(fields),
                    conditions=" AND ".join(conditions),
                ),
                tuple(params),
            )
            return cursor.rowcount
    finally:
        conn.close()
