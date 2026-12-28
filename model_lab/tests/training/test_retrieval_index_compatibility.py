from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from application.rag.core.errors import AppError
from application.rag.retrieval.vector_store.base import VectorRecord
from application.rag.retrieval.vector_store.lancedb_store import LanceDBVectorStore


def record(chunk_id, doc_id, vector):
    return VectorRecord(chunk_id, doc_id, chunk_id - 1, "title", "hash", "indexed", vector)


@pytest.mark.parametrize("bad", [[], [0, 0], [1, 0, 0], [float("nan"), 0], [float("inf"), 0], [[0], [1, 2]]])
def test_malformed_batch_is_rejected_before_database_contact(monkeypatch, bad):
    store = LanceDBVectorStore()
    connect = Mock(side_effect=AssertionError("invalid batch reached the store"))
    monkeypatch.setattr(store, "_connect", connect)
    with pytest.raises(AppError):
        store.upsert([record(1, 1, [1, 0]), record(2, 1, bad)])
    connect.assert_not_called()


def test_cosine_roundoff_preserves_identical_vector_scores(tmp_path):
    pytest.importorskip("lancedb")
    np = pytest.importorskip("numpy")
    vectors = np.random.default_rng(43).normal(size=(16, 896)).astype(np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    store = LanceDBVectorStore(uri=str(tmp_path), table_name="vectors")
    store.upsert([record(i, 1, vector) for i, vector in enumerate(vectors, 1)])
    for expected_id, vector in enumerate(vectors, 1):
        [hit] = store.search(vector, top_k=1)
        assert hit.chunk_id == expected_id
        assert 0.0 <= hit.distance < 1e-5
        assert hit.score == pytest.approx(1.0, abs=1e-5)


def test_lancedb_table_listing_follows_pagination_and_propagates_errors():
    store = LanceDBVectorStore(table_name="wanted")
    db = Mock()
    db.list_tables.side_effect = [
        SimpleNamespace(tables=["other"], page_token="next"),
        SimpleNamespace(tables=["wanted"], page_token=None),
        OSError("storage unavailable"),
    ]
    assert store._table_exists(db)
    db.list_tables.assert_called_with(page_token="next")
    with pytest.raises(OSError, match="storage unavailable"):
        store._table_exists(db)
    db.open_table.assert_not_called()


def test_metadata_scans_are_filtered_and_keep_empty_table_dimension(tmp_path):
    pytest.importorskip("lancedb")
    store = LanceDBVectorStore(uri=str(tmp_path), table_name="vectors")
    store.upsert([record(i, i % 2 + 1, [1, 0]) for i in range(1, 16)])
    assert len(store.list_vector_refs()) == 15
    assert store.list_vector_refs(limit=0) == []
    refs = store.list_vector_refs(document_ids=[2], limit=3)
    assert len(refs) == 3
    assert all(row["document_id"] == 2 and "vector" not in row for row in refs)
    summary = store.capacity(document_sample_limit=1)
    assert summary["vector_count"] == 15
    assert summary["dimension"] == 2
    assert summary["status_counts"] == {"indexed": 15}
    assert summary["top_documents"] == [{"doc_id": 2, "vector_count": 8}]
    store.delete_document(1)
    store.delete_document(2)
    summary = store.capacity()
    assert summary["vector_count"] == 0
    assert summary["dimension"] == 2


def test_failed_merge_never_deletes_or_appends_as_fallback(monkeypatch):
    store = LanceDBVectorStore()
    db = Mock()
    table = db.open_table.return_value
    table.schema.field.return_value.type.list_size = 2
    operation = table.merge_insert.return_value
    operation.when_matched_update_all.return_value = operation
    operation.when_not_matched_insert_all.return_value = operation
    operation.when_not_matched_by_source_delete.return_value = operation
    operation.execute.side_effect = RuntimeError("write failed")
    monkeypatch.setattr(store, "_connect", lambda: db)
    monkeypatch.setattr(store, "_table_exists", lambda _: True)
    with pytest.raises(RuntimeError, match="write failed"):
        store.upsert([record(1, 42, [1, 0])])
    table.delete.assert_not_called()
    table.add.assert_not_called()


def test_dimension_mismatch_preserves_existing_lancedb_vectors(tmp_path):
    pytest.importorskip("lancedb")
    store = LanceDBVectorStore(uri=str(tmp_path), table_name="example_vectors")
    assert store.upsert([
        record(1, 10, [1, 0]), record(2, 10, [0, 1]), record(3, 11, [0.1, 0.8]),
    ])["dimension"] == 2
    with pytest.raises(AppError, match="dimension") as error:
        store.upsert([record(1, 10, [1, 0, 0])])
    assert error.value.http_status == 409
    with pytest.raises(AppError, match="dimension"):
        store.search([1, 0, 0], top_k=3)
    assert {hit.chunk_id for hit in store.search([1, 0], top_k=3)} == {1, 2, 3}

    store.upsert([record(2, 10, [1, 0]), record(4, 10, [0, 1])])
    hits = store.search([1, 0], top_k=4)
    assert len(hits) == 3
    assert {hit.chunk_id for hit in hits} == {2, 3, 4}
    assert hits[0].chunk_id == 2
