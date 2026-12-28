"""Online LanceDB retrieval, result hydration and labelled ranking metrics."""

import numpy as np
import pytest

from application.rag.core.errors import AppError
from application.rag.modules.retrieval import service as retrieval_service


def test_search_in_documents_lancedb_hydrates_chunks_and_metrics(monkeypatch):
    monkeypatch.setattr(retrieval_service, "RETRIEVAL_RECALL_PROVIDER", "lancedb")
    monkeypatch.setattr(retrieval_service, "RERANK_ENABLE", True)
    monkeypatch.setattr(retrieval_service, "RETRIEVAL_DENSE_TOP_K", 50)
    monkeypatch.setattr(
        retrieval_service,
        "list_ready_document_ids",
        lambda user_id=None, embedding_model=None, limit=1000: [1, 2],
    )
    monkeypatch.setattr(
        retrieval_service,
        "get_document_index_by_doc_id",
        lambda doc_id, *, user_id: {
            "doc_id": doc_id,
            "index_status": "indexed",
            "index_type": "lancedb",
            "status": "READY",
            "embedding_model": retrieval_service.get_embedding_model_name(),
            "dimension": 2,
            "index_path": "",
            "mapping_path": "",
            "chunk_count": 1,
        },
    )
    monkeypatch.setattr(
        retrieval_service,
        "embed_query",
        lambda query: np.asarray([1.0, 0.0], dtype="float32"),
    )

    lancedb_calls = []

    def fake_lancedb(query_vector, top_k, doc_ids=None):
        lancedb_calls.append(
            {
                "query_vector": query_vector.tolist(),
                "top_k": top_k,
                "doc_ids": doc_ids,
            }
        )
        return [
            {
                "doc_id": 2,
                "chunk_id": 201,
                "chunk_index": 0,
                "score": 0.9,
                "lancedb_score": 0.9,
                "lancedb_distance": 0.1,
                "lancedb_rank": 1,
                "content_hash": "hash-201",
            },
            {
                "doc_id": 1,
                "chunk_id": 101,
                "chunk_index": 1,
                "score": 0.8,
                "lancedb_score": 0.8,
                "lancedb_distance": 0.2,
                "lancedb_rank": 2,
                "content_hash": "hash-101",
            },
        ]

    chunk_lookup_calls = []

    def fake_list_chunks_by_ids(chunk_ids, *, doc_ids):
        assert doc_ids == [1, 2]
        chunk_lookup_calls.append(list(chunk_ids))
        return [
            {
                "id": 101,
                "doc_id": 1,
                "chunk_index": 1,
                "content": "mysql chunk 101",
                "tokens_est": 3,
            },
            {
                "id": 201,
                "doc_id": 2,
                "chunk_index": 0,
                "content": "mysql chunk 201",
                "tokens_est": 3,
            },
        ]

    def fake_rerank(query, hits, final_top_k, recall_provider):
        ranked = []
        for rank, hit in enumerate(hits[:final_top_k], start=1):
            item = dict(hit)
            item["rank"] = rank
            ranked.append(item)
        return ranked, {"used": False, "fallback": True}

    monkeypatch.setattr(retrieval_service, "search_lancedb_index", fake_lancedb)
    monkeypatch.setattr(retrieval_service, "list_chunks_by_ids", fake_list_chunks_by_ids)
    monkeypatch.setattr(retrieval_service, "rerank_hits", fake_rerank)

    result = retrieval_service.search_in_documents(
        query="hello",
        top_k=2,
        track_metric=False,
    )

    assert result["doc_ids"] == [1, 2]
    assert result["doc_count"] == 2
    assert result["top_k"] == 2
    assert result["candidate_top_k"] == 50
    assert [hit["chunk_id"] for hit in result["hits"]] == [201, 101]
    assert [hit["content"] for hit in result["hits"]] == ["mysql chunk 201", "mysql chunk 101"]
    assert lancedb_calls == [
        {
            "query_vector": [1.0, 0.0],
            "top_k": 50,
            "doc_ids": [1, 2],
        }
    ]
    assert chunk_lookup_calls == [[201, 101]]
    assert result["metrics"]["recall_provider"] == "lancedb"
    assert result["metrics"]["lancedb_candidate_count"] == 2
    assert result["metrics"]["mysql_hydrated_candidate_count"] == 2
    assert result["metrics"]["candidate_count"] == 2
    assert result["metrics"]["lancedb_ms"] >= 0
    assert not ({"faiss_ms", "bm25_ms", "rrf_ms", "context_expansion"} & result["metrics"].keys())


@pytest.mark.parametrize("provider", ["faiss", "hybrid_rrf", "lance", "dense", "bm25", ""])
def test_unsupported_provider_never_silently_uses_lancedb(monkeypatch, provider):
    monkeypatch.setattr(retrieval_service, "RETRIEVAL_RECALL_PROVIDER", provider)
    with pytest.raises(AppError, match="must be lancedb"):
        retrieval_service.search_in_documents(query="text", doc_id=1, track_metric=False)


def test_document_relative_indexes_are_ambiguous_for_multi_document_search(monkeypatch):
    monkeypatch.setattr(retrieval_service, "RETRIEVAL_RECALL_PROVIDER", "lancedb")
    monkeypatch.setattr(retrieval_service, "get_embedding_model_name", lambda: "test")
    monkeypatch.setattr(retrieval_service, "list_ready_document_ids", lambda **kwargs: [1, 2])
    with pytest.raises(AppError, match="multi-document"):
        retrieval_service.search_in_documents(
            query="text", relevant_chunk_indexes=[0], track_metric=False,
        )


def test_ambiguous_relevance_labels_cannot_inflate_ranking_metrics():
    hits = [
        {"doc_id": 1, "chunk_id": 4, "chunk_index": 0},
        {"doc_id": 2, "chunk_id": 5, "chunk_index": 0},
    ]
    with pytest.raises(AppError, match="multi-document"):
        retrieval_service._evaluate_retrieval_hits(hits, relevant_chunk_indexes=[0])
    with pytest.raises(AppError, match="either"):
        retrieval_service._evaluate_retrieval_hits(
            hits[:1], relevant_chunk_ids=[4], relevant_chunk_indexes=[0],
        )
    result = retrieval_service._evaluate_retrieval_hits(hits, relevant_chunk_ids=[5])
    assert result["recall_at_k"] == 1
    assert result["mrr"] == 0.5
    assert result["ndcg"] == pytest.approx(0.63093)


def test_each_relevant_chunk_is_counted_once_and_ideal_ranking_uses_requested_k():
    hit = {"doc_id": 1, "chunk_id": 4, "chunk_index": 0}
    result = retrieval_service._evaluate_retrieval_hits([hit, hit], relevant_chunk_indexes=[0, 0])
    assert result["relevant_hit_count"] == result["relevant_count"] == 1
    assert result["recall_at_k"] == result["ndcg"] == result["mrr"] == 1
    partial = retrieval_service._evaluate_retrieval_hits([hit], relevant_chunk_ids=[4, 5], top_k=2)
    assert partial["recall_at_k"] == 0.5
    assert partial["ndcg"] == pytest.approx(0.613147)
    empty = retrieval_service._evaluate_retrieval_hits([], relevant_chunk_ids=[4], top_k=2)
    assert empty["recall_at_k"] == empty["mrr"] == empty["ndcg"] == 0

def test_search_metrics_schema_and_monitor_report_use_active_backend(monkeypatch):
    from application.rag.modules.monitor import request_metrics
    from application.rag.modules.retrieval.schemas import SearchHit, SearchMetrics

    assert SearchMetrics(relevant_hit_count=2).model_dump()["relevant_hit_count"] == 2
    for model in (SearchHit, SearchMetrics):
        assert not any(key.startswith(("faiss_", "bm25_", "rrf_")) for key in model.model_fields)
    monkeypatch.setattr(request_metrics, "list_request_metrics", lambda **kw: [
        {"request_type": "retrieval", "status": "success", "extra": {"lancedb_ms": 7}},
    ])
    quality = request_metrics.summarize_request_metrics()["quality"]
    assert quality["lancedb_ms"]["p50"] == 7
    assert "faiss_ms" not in quality
