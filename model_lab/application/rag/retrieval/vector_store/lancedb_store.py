import math
import re
import shutil
import time
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterable, List, Optional

from application.rag.core.config import LANCEDB_PATH, LANCEDB_TABLE
from application.rag.core.error_codes import ERR_INTERNAL_ERROR, ERR_INVALID_REQUEST
from application.rag.core.errors import AppError
from application.rag.retrieval.vector_store.base import VectorRecord, VectorSearchHit


def _import_lancedb():
    try:
        import lancedb
    except Exception as exc:
        raise AppError(
            ERR_INTERNAL_ERROR,
            "lancedb dependency is not available: {0}".format(exc),
            http_status=500,
        ) from exc
    return lancedb


def _import_numpy():
    try:
        import numpy as np
    except Exception as exc:
        raise AppError(
            ERR_INTERNAL_ERROR,
            "numpy dependency is not available for vector search: {0}".format(exc),
            http_status=500,
        ) from exc
    return np


def _normalize_vector(vector: Any) -> List[float]:
    np = _import_numpy()
    try:
        with np.errstate(over="raise", invalid="raise"):
            array = np.asarray(vector, dtype="float32")
    except (ValueError, TypeError, FloatingPointError, OverflowError) as exc:
        raise AppError(ERR_INTERNAL_ERROR, "invalid embedding vector") from exc
    if array.ndim != 1 or not np.isfinite(array).all() or not np.any(array):
        raise AppError(ERR_INTERNAL_ERROR, "cosine search requires a nonzero, finite embedding vector")
    return array.tolist()


def _vector_dimension(table) -> int:
    try:
        return table.schema.field("vector").type.list_size
    except (KeyError, AttributeError) as exc:
        raise AppError(ERR_INTERNAL_ERROR, "LanceDB table has no fixed-size vector column", http_status=409) from exc


def _check_dimension(table, dimension: int) -> None:
    expected = _vector_dimension(table)
    if dimension != expected:
        raise AppError(
            ERR_INTERNAL_ERROR,
            f"LanceDB vector dimension mismatch: table={expected}, model={dimension}. "
            "Choose a new LANCEDB_TABLE and rebuild the index.",
            http_status=409,
        )


def _normalize_document_ids(document_ids: Optional[Iterable[int]]) -> List[int]:
    normalized = []
    seen = set()
    for value in document_ids or []:
        try:
            document_id = int(value)
        except (TypeError, ValueError):
            continue
        if document_id <= 0 or document_id in seen:
            continue
        seen.add(document_id)
        normalized.append(document_id)
    return normalized


def _cosine_distance(distance: Any) -> float | None:
    try:
        value = float(distance)
    except (TypeError, ValueError):
        return None
    # Float32 dot products can put identical vectors just below distance zero.
    return min(2.0, max(0.0, value)) if math.isfinite(value) else None


def _directory_size_bytes(path: Path, *, validate_copy: bool = False) -> int:
    if not path.exists():
        return 0

    total = 0
    for item in path.rglob("*"):
        try:
            if validate_copy and item.is_symlink():
                raise AppError(ERR_INVALID_REQUEST, "LanceDB copies cannot contain symbolic links")
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            if validate_copy:
                raise
            continue
    return total


def _require_unused_backup_path(path: Path) -> None:
    if path.exists() or path.is_symlink():
        raise AppError(ERR_INTERNAL_ERROR, f"LanceDB backup target already exists: {path}", http_status=409)


def _install_index_copy(source: Path, target: Path, safety_backup: Path | None = None) -> int:
    # Resolve both paths before creating anything inside the destination tree.
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise AppError(ERR_INVALID_REQUEST, "LanceDB source and destination overlap")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".lancedb-copy-") as staging:
        staged = Path(staging) / "index"
        # Never follow links into a live index or back into the staging directory.
        shutil.copytree(source, staged, symlinks=True)
        size = _directory_size_bytes(staged, validate_copy=True)
        if not size:
            raise AppError(ERR_INVALID_REQUEST, "LanceDB source is empty")

        if safety_backup is not None:
            _require_unused_backup_path(safety_backup)
            target.rename(safety_backup)
        try:
            staged.rename(target)
        except Exception:
            if safety_backup is not None:
                safety_backup.rename(target)
            raise
        return size


def _safe_label(value: Optional[str]) -> str:
    label = (value or "").strip()
    if not label:
        return ""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", label).strip("._")


class LanceDBVectorStore:
    def __init__(self, uri: Optional[str] = None, table_name: Optional[str] = None):
        self.uri = uri or LANCEDB_PATH
        self.table_name = table_name or LANCEDB_TABLE

    def _connect(self):
        Path(self.uri).mkdir(parents=True, exist_ok=True)
        return _import_lancedb().connect(self.uri)

    def _table_exists(self, db) -> bool:
        page = db.list_tables()
        while self.table_name not in page.tables:
            if not page.page_token:
                return False
            page = db.list_tables(page_token=page.page_token)
        return True

    def _open_table(self, required: bool = True):
        db = self._connect()
        if self._table_exists(db):
            return db.open_table(self.table_name)
        if required:
            raise AppError(
                ERR_INTERNAL_ERROR,
                "LanceDB table not found: {0}".format(self.table_name),
                http_status=500,
            )
        return None

    def table_exists(self) -> bool:
        db = self._connect()
        return self._table_exists(db)

    def list_vector_refs(
        self,
        document_ids: Optional[Iterable[int]] = None,
        limit: Optional[int] = None,
    ) -> List[dict]:
        if limit is not None and limit <= 0:
            return []
        table = self._open_table(required=False)
        if table is None:
            return []

        query = table.search().select(["chunk_id", "document_id", "chunk_index", "content_hash", "status"])
        normalized_document_ids = _normalize_document_ids(document_ids)
        if normalized_document_ids:
            query = query.where(f"document_id IN ({', '.join(map(str, normalized_document_ids))})")

        refs = []
        for row in query.limit(limit).to_list():
            try:
                document_id = int(row.get("document_id"))
                chunk_id = int(row.get("chunk_id"))
                chunk_index = int(row.get("chunk_index"))
            except (TypeError, ValueError):
                continue
            refs.append(
                {
                    "chunk_id": chunk_id,
                    "document_id": document_id,
                    "chunk_index": chunk_index,
                    "content_hash": row.get("content_hash") or "",
                    "status": row.get("status") or "",
                }
            )
        return refs

    def capacity(self, document_sample_limit: int = 20) -> dict:
        path = Path(self.uri)
        table = self._open_table(required=False)
        table_exists = table is not None
        row_count = 0
        dimension = 0
        status_counts = {}
        top_documents = []
        document_count = 0

        if table_exists:
            dimension = _vector_dimension(table)
            document_counter = Counter()
            status_counter = Counter()
            metadata = table.search().select(["document_id", "status"])
            for batch in metadata.to_batches(batch_size=4096):
                row_count += batch.num_rows
                document_counter.update(doc_id for doc_id in batch.column("document_id").to_pylist() if doc_id is not None)
                status_counter.update(value for value in batch.column("status").to_pylist() if value)
            document_count = len(document_counter)
            status_counts = dict(status_counter)
            top_documents = [
                {"doc_id": doc_id, "vector_count": count}
                for doc_id, count in document_counter.most_common(
                    max(1, int(document_sample_limit or 20))
                )
            ]

        return {
            "index_type": "lancedb",
            "uri": self.uri,
            "table_name": self.table_name,
            "table_exists": table_exists,
            "row_count": row_count,
            "vector_count": row_count,
            "document_count": document_count,
            "dimension": dimension,
            "status_counts": status_counts,
            "top_documents": top_documents,
            "disk_bytes": _directory_size_bytes(path),
            "path_exists": path.exists(),
        }

    def delete_chunk_ids(self, chunk_ids: Iterable[int]) -> int:
        normalized = []
        seen = set()
        for value in chunk_ids or []:
            try:
                chunk_id = int(value)
            except (TypeError, ValueError):
                continue
            if chunk_id <= 0 or chunk_id in seen:
                continue
            seen.add(chunk_id)
            normalized.append(chunk_id)

        if not normalized:
            return 0

        table = self._open_table(required=False)
        if table is None:
            return 0

        deleted_count = 0
        batch_size = 500
        for start in range(0, len(normalized), batch_size):
            batch = normalized[start:start + batch_size]
            table.delete(
                "chunk_id IN ({0})".format(
                    ", ".join(str(item) for item in batch)
                )
            )
            deleted_count += len(batch)
        return deleted_count

    def backup(self, backup_dir: Optional[str] = None, label: Optional[str] = None) -> dict:
        source = Path(self.uri).resolve()
        if not source.exists() or not source.is_dir():
            raise AppError(
                ERR_INTERNAL_ERROR,
                "LanceDB path not found: {0}".format(source),
                http_status=404,
            )

        timestamp = time.strftime("%Y%m%d%H%M%S")
        suffix = _safe_label(label)
        backup_name = "{0}_{1}".format(self.table_name, timestamp)
        if suffix:
            backup_name = "{0}_{1}".format(backup_name, suffix)

        if Path(backup_name).name != backup_name:
            raise AppError(ERR_INVALID_REQUEST, "LanceDB backup name must not contain path components")
        target_root = (Path(backup_dir) if backup_dir else source.parent / "lancedb_backups").resolve()
        target = target_root / backup_name
        _require_unused_backup_path(target)
        backup_bytes = _install_index_copy(source, target)
        return {
            "index_type": "lancedb",
            "uri": self.uri,
            "table_name": self.table_name,
            "backup_path": str(target),
            "backup_bytes": backup_bytes,
            "created_at": timestamp,
        }

    def restore(self, backup_path: str, overwrite: bool = False) -> dict:
        if not backup_path or not str(backup_path).strip():
            raise AppError(ERR_INVALID_REQUEST, "backup_path is required")
        source = Path(backup_path).resolve()
        if not source.exists() or not source.is_dir():
            raise AppError(
                ERR_INTERNAL_ERROR,
                "LanceDB backup path not found: {0}".format(source),
                http_status=404,
            )

        target = Path(self.uri).resolve()
        if target.exists() and not target.is_dir():
            raise AppError(ERR_INTERNAL_ERROR, "LanceDB target must be a directory", http_status=409)
        safety_backup = None
        target_has_content = target.exists() and any(target.iterdir())
        if target_has_content and not overwrite:
            raise AppError(
                ERR_INTERNAL_ERROR,
                "LanceDB path is not empty; pass overwrite=true to restore",
                http_status=409,
            )

        if target_has_content:
            safety_backup = target.parent / "{0}.pre_restore_{1}".format(
                target.name,
                time.strftime("%Y%m%d%H%M%S"),
            )
            _require_unused_backup_path(safety_backup)

        restored_bytes = _install_index_copy(source, target, safety_backup)
        return {
            "index_type": "lancedb",
            "uri": self.uri,
            "table_name": self.table_name,
            "restored_from": str(source),
            "restored_bytes": restored_bytes,
            "pre_restore_backup_path": str(safety_backup) if safety_backup else None,
            "overwritten": bool(target_has_content),
        }

    @staticmethod
    def _record_to_dict(record: VectorRecord) -> dict:
        return {
            "chunk_id": int(record.chunk_id),
            "document_id": int(record.document_id),
            "chunk_index": int(record.chunk_index),
            "title": record.title or "",
            "content_hash": record.content_hash or "",
            "status": record.status or "indexed",
            "vector": _normalize_vector(record.vector),
        }

    def upsert(self, records: List[VectorRecord]) -> dict:
        rows = [self._record_to_dict(record) for record in records]
        if not rows:
            return {
                "index_type": "lancedb",
                "uri": self.uri,
                "table_name": self.table_name,
                "dimension": 0,
                "chunk_count": 0,
                "created": False,
            }

        dimension = len(rows[0]["vector"])
        if any(len(row["vector"]) != dimension for row in rows):
            raise AppError(ERR_INTERNAL_ERROR, "inconsistent embedding dimensions within the same batch")
        db = self._connect()
        created = False
        if not self._table_exists(db):
            db.create_table(self.table_name, data=rows)
            created = True
        else:
            table = db.open_table(self.table_name)
            _check_dimension(table, dimension)
            document_ids = sorted({row["document_id"] for row in rows})
            # Replace only the affected documents in one merge. A failed write must
            # not remove their previous vectors or append a second copy.
            (
                table.merge_insert("chunk_id")
                .when_matched_update_all()
                .when_not_matched_insert_all()
                .when_not_matched_by_source_delete(f"document_id IN ({', '.join(map(str, document_ids))})")
                .execute(rows)
            )

        return {
            "index_type": "lancedb",
            "uri": self.uri,
            "table_name": self.table_name,
            "dimension": dimension,
            "chunk_count": len(rows),
            "created": created,
        }

    def delete_document(self, document_id: int) -> int:
        table = self._open_table(required=False)
        if table is None:
            return 0
        table.delete("document_id = {0}".format(int(document_id)))
        return 1

    def _where_clause(self, document_ids: Optional[Iterable[int]]) -> str:
        parts = ["status = 'indexed'"]
        normalized_document_ids = _normalize_document_ids(document_ids)
        if normalized_document_ids:
            parts.append(
                "document_id IN ({0})".format(
                    ", ".join(str(item) for item in normalized_document_ids)
                )
            )
        return " AND ".join(parts)

    def search(
        self,
        query_vector: Any,
        top_k: int,
        document_ids: Optional[Iterable[int]] = None,
    ) -> List[VectorSearchHit]:
        if top_k <= 0:
            return []

        table = self._open_table(required=False)
        if table is None:
            return []

        vector = _normalize_vector(query_vector)
        _check_dimension(table, len(vector))
        query = table.search(vector).distance_type("cosine")
        query = query.where(self._where_clause(document_ids)).limit(int(top_k))
        query = query.select([
            "chunk_id", "document_id", "chunk_index", "title", "content_hash", "status", "_distance",
        ])

        rows = query.to_list()
        hits = []
        for rank, row in enumerate(rows, start=1):
            distance = _cosine_distance(row.get("_distance"))
            hits.append(
                VectorSearchHit(
                    chunk_id=int(row.get("chunk_id")),
                    document_id=int(row.get("document_id")),
                    chunk_index=int(row.get("chunk_index")),
                    title=row.get("title") or "",
                    content_hash=row.get("content_hash") or "",
                    status=row.get("status") or "",
                    score=1.0 / (1.0 + distance) if distance is not None else 0.0,
                    distance=distance,
                    rank=rank,
                )
            )
        return hits
