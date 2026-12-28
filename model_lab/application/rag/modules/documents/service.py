import os
from pathlib import Path

import pymysql

from application.rag.core.config import MAX_DOCUMENT_SIZE_BYTES
from application.rag.modules.documents.schemas import DocumentIndexStatus, DocumentState
from application.rag.core.error_codes import (
    ERR_DB_ERROR,
    ERR_DOCUMENT_NOT_FOUND,
    ERR_INVALID_REQUEST,
    ERR_SUBMISSION_REJECTED,
)
from application.rag.core.errors import AppError
from application.rag.core.logger import logger
from application.rag.infra.storage import build_upload_path, document_path, resolve_storage_path, save_bytes_to_path
from application.rag.modules.documents.repo import (
    create_document_record,
    delete_document_by_id,
    get_document_by_id,
    get_document_index_by_doc_id,
    list_documents,
)
from application.rag.modules.ingest.chunking_service import validate_supported_document_filename
from application.rag.modules.ingest.web_page_service import fetch_web_page_document
from application.rag.shared.hash_utils import sha256_bytes
from application.rag.retrieval.indexing_service import delete_document_vectors


def _store_document(user_id: int, filename: str, mime: str, content: bytes) -> dict:
    if not content:
        raise AppError(ERR_INVALID_REQUEST, "empty document")
    if len(content) > MAX_DOCUMENT_SIZE_BYTES:
        raise AppError(ERR_INVALID_REQUEST, f"document exceeds {MAX_DOCUMENT_SIZE_BYTES} bytes", http_status=413)

    file_path = build_upload_path(filename)
    save_bytes_to_path(content, file_path)
    try:
        doc_id = create_document_record(
            user_id=user_id,
            filename=filename,
            mime=mime,
            sha256=sha256_bytes(content),
            size_bytes=len(content),
            storage_path=document_path(file_path),
            status=DocumentState.UPLOADED,
        )
    except Exception as exc:
        try:
            Path(file_path).unlink(missing_ok=True)
        except OSError:
            logger.exception("failed to clean up upload after document insert failure")
        if isinstance(exc, pymysql.err.IntegrityError) and exc.args:
            if exc.args[0] == 1062:
                raise AppError(ERR_INVALID_REQUEST, "document already exists for this user", http_status=409) from exc
            if exc.args[0] == 1452:
                raise AppError(ERR_INVALID_REQUEST, "unknown user", http_status=400) from exc
        logger.exception("document insert failed")
        raise AppError(ERR_DB_ERROR, "failed to store document metadata") from exc
    return {
        "doc_id": doc_id,
        "filename": filename,
        "status": DocumentState.UPLOADED,
        "index_status": DocumentIndexStatus.NOT_INDEXED,
    }


def save_uploaded_document(user_id: int, upload_file) -> dict:
    filename = upload_file.filename or ""
    validate_supported_document_filename(filename)
    return _store_document(
        user_id, filename, upload_file.content_type or "application/octet-stream",
        upload_file.file.read(MAX_DOCUMENT_SIZE_BYTES + 1),
    )


def save_web_document(user_id: int, url: str) -> dict:
    page = fetch_web_page_document(url)
    return {
        **_store_document(user_id, page.filename, page.mime, page.content_bytes),
        "source_url": page.url,
        "final_url": page.final_url,
        "title": page.title,
    }


def save_and_ingest_web_document(user_id: int, url: str) -> dict:
    from application.rag.modules.tasks.service import submit_ingest_job

    document = save_web_document(user_id=user_id, url=url)
    doc_id = document["doc_id"]
    try:
        job = submit_ingest_job(doc_id)
    except AppError as exc:
        if exc.code != ERR_SUBMISSION_REJECTED:
            raise
        rolled_back = False
        try:
            delete_document(doc_id)
            rolled_back = True
        except Exception:
            logger.exception("failed to roll back rejected web document doc_id=%s", doc_id)
        exc.data = {"doc_id": doc_id, "rolled_back": rolled_back}
        raise
    return {**document, **job}


def _remove_file_if_exists(path):
    if not path:
        return False

    resolved_path = resolve_storage_path(path)
    if not resolved_path or not os.path.exists(resolved_path):
        return False

    os.remove(resolved_path)
    return True


def delete_document(doc_id):
    try:
        row = get_document_by_id(doc_id)
        if not row:
            raise AppError(ERR_DOCUMENT_NOT_FOUND, "document not found", http_status=404)

        index_row = get_document_index_by_doc_id(doc_id)
        index_paths = []
        if index_row:
            index_paths.extend([index_row.get("index_path"), index_row.get("mapping_path")])

        stats = delete_document_by_id(doc_id)
        if stats.get("deleted_documents", 0) <= 0:
            raise AppError(ERR_DOCUMENT_NOT_FOUND, "document not found", http_status=404)

        try:
            delete_document_vectors(doc_id)
        except Exception:
            logger.exception("failed to delete LanceDB vectors for doc_id=%s", doc_id)

        deleted_files = []
        for path in [row.get("storage_path"), *index_paths]:
            try:
                if _remove_file_if_exists(path):
                    deleted_files.append(path)
            except Exception:
                logger.exception("failed to delete document file: %s", path)
                raise

        return {
            "doc_id": doc_id,
            "deleted": True,
            "deleted_files": deleted_files,
            **stats,
        }
    except AppError:
        raise
    except Exception as e:
        logger.exception("delete_document failed")
        raise AppError(ERR_DB_ERROR, "failed to delete document") from e


def get_document_detail(doc_id):
    try:
        row = get_document_by_id(doc_id)
        if not row:
            raise AppError(ERR_DOCUMENT_NOT_FOUND, "document not found", http_status=404)

        return {
            "doc_id": row["id"],
            "user_id": row["user_id"],
            "filename": row["filename"],
            "mime": row["mime"],
            "size_bytes": row["size_bytes"],
            "status": row["status"],
            "index_status": row.get("index_status"),
            "storage_path": row["storage_path"],
            "error_message": row["error_message"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "updated_at": row.get("updated_at").isoformat() if row.get("updated_at") else None,
        }
    except AppError:
        raise
    except Exception as e:
        logger.exception("get_document_detail failed")
        raise AppError(ERR_DB_ERROR, "failed to read document") from e


def list_document_items(user_id=None, status=None, limit=100):
    try:
        rows = list_documents(user_id=user_id, status=status, limit=limit)
        result = []
        for row in rows:
            chunk_count = row.get("chunk_count")
            index_status = row.get("index_status")
            result.append(
                {
                    "doc_id": row["id"],
                    "user_id": row["user_id"],
                    "filename": row["filename"],
                    "mime": row["mime"],
                    "size_bytes": row["size_bytes"],
                    "status": row["status"],
                    "storage_path": row["storage_path"],
                    "error_message": row.get("error_message"),
                    "error": row.get("error_message"),
                    "chunks": chunk_count,
                    "vectorized": index_status == DocumentIndexStatus.INDEXED,
                    "index_status": index_status,
                    "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
                    "updated_at": row.get("updated_at").isoformat() if row.get("updated_at") else None,
                }
            )
        return {"items": result}
    except Exception as e:
        logger.exception("list_document_items failed")
        raise AppError(ERR_DB_ERROR, "failed to list documents") from e
