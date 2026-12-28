"""共用检索链路：限制就绪文档、向量召回、MySQL 补正文、可选重排及指标汇总。"""

import math
import time

from application.rag.core.config import (
    RETRIEVAL_DENSE_TOP_K,
    RETRIEVAL_RERANK_TOP_K,
    RERANK_ENABLE,
    RETRIEVAL_RECALL_PROVIDER,
)
from application.rag.core.error_codes import (
    ERR_DOCUMENT_NOT_FOUND,
    ERR_INDEX_NOT_FOUND,
    ERR_INTERNAL_ERROR,
    ERR_INVALID_REQUEST,
)
from application.rag.core.errors import AppError
from application.rag.core.logger import logger

from application.rag.modules.documents.repo import (
    documents_belong_to_user,
    get_document_index_by_doc_id,
    list_chunks_by_ids,
    list_ready_document_ids,
)
from application.rag.modules.documents.schemas import DocumentIndexStatus
from application.rag.modules.ingest.embedding_service import (
    embed_query,
    get_embedding_model_name,
)
from application.rag.modules.monitor.request_metrics import (
    estimate_text_tokens,
    is_timeout_error,
    record_request_metric,
)
from application.rag.modules.retrieval.lancedb_service import search_lancedb_index
from application.rag.modules.retrieval.reranker_service import rerank_hits


def _build_snippet(text, max_len=180):
    text = (text or "").strip().replace("\n", " ")
    if len(text) <= max_len:
        return text
    return text[:max_len] + "..."


def _format_lancedb_hit(item, chunk_row):
    content = chunk_row.get("content") or chunk_row.get("text") or ""
    score = round(float(item.get("lancedb_score", item.get("score") or 0.0)), 6)
    return {
        "doc_id": chunk_row.get("doc_id") or item.get("doc_id"),
        "chunk_id": chunk_row.get("id") or item.get("chunk_id"),
        "chunk_index": chunk_row.get("chunk_index", item.get("chunk_index")),
        "score": score,
        "lancedb_score": score,
        "lancedb_distance": item.get("lancedb_distance"),
        "lancedb_rank": item.get("lancedb_rank"),
        "content_hash": item.get("content_hash"),
        "content": content,
        "snippet": _build_snippet(content),
    }


def _hydrate_lancedb_hits(lancedb_hits, doc_ids):
    """按召回 ID 批量读取 MySQL 正文，保持召回顺序；已删除或无法对应的 chunk 不进入证据。"""
    allowed = set(doc_ids)
    scoped_hits = [hit for hit in lancedb_hits if hit.get("doc_id") in allowed]
    if not scoped_hits:
        return []

    rows = list_chunks_by_ids([hit.get("chunk_id") for hit in scoped_hits], doc_ids=doc_ids)
    rows_by_id = {int(row["id"]): row for row in rows if row.get("id") is not None}
    hydrated_hits = []
    for hit in scoped_hits:
        try:
            chunk_id = int(hit.get("chunk_id"))
        except (TypeError, ValueError):
            continue
        chunk_row = rows_by_id.get(chunk_id)
        if not chunk_row or chunk_row["doc_id"] != hit["doc_id"]:
            continue
        hydrated_hits.append(_format_lancedb_hit(hit, chunk_row))
    return hydrated_hits


def _rank_source_hits(hits, score_field, rank_field):
    hits.sort(
        key=lambda item: item.get(score_field) if item.get(score_field) is not None else float("-inf"),
        reverse=True,
    )
    for rank, item in enumerate(hits, start=1):
        item[rank_field] = rank
    return hits


def _validate_relevance_scope(doc_ids, relevant_chunk_ids, relevant_chunk_indexes) -> None:
    if not relevant_chunk_indexes:
        return
    if relevant_chunk_ids:
        raise AppError(ERR_INVALID_REQUEST, "choose either relevant_chunk_ids or relevant_chunk_indexes")
    if len(set(doc_ids)) > 1:
        raise AppError(ERR_INVALID_REQUEST, "use relevant_chunk_ids for multi-document evaluation")


def _evaluate_retrieval_hits(
    hits, relevant_chunk_ids=None, relevant_chunk_indexes=None, *, top_k: int | None = None
) -> dict:
    if not relevant_chunk_ids and not relevant_chunk_indexes:
        return {}
    _validate_relevance_scope(
        (hit.get("doc_id") for hit in hits), relevant_chunk_ids, relevant_chunk_indexes
    )
    field = "chunk_id" if relevant_chunk_ids else "chunk_index"
    remaining = {int(value) for value in (relevant_chunk_ids or relevant_chunk_indexes)}
    relevant_count = len(remaining)
    first_relevant_rank = None
    dcg = 0.0
    for rank, hit in enumerate(hits[:top_k], start=1):
        value = hit.get(field)
        if value is None or int(value) not in remaining:
            continue
        remaining.remove(int(value))
        if first_relevant_rank is None:
            first_relevant_rank = rank
        dcg += 1.0 / math.log2(rank + 1)

    matched = relevant_count - len(remaining)
    ideal_hits = min(relevant_count, top_k if top_k is not None else len(hits))
    ideal_dcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_hits + 1))
    return {
        "relevant_count": relevant_count,
        "relevant_hit_count": matched,
        "recall_at_k": round(matched / relevant_count, 6),
        "mrr": round(1.0 / first_relevant_rank, 6) if first_relevant_rank else 0.0,
        "ndcg": round(dcg / ideal_dcg, 6) if ideal_dcg > 0 else 0.0,
    }


def resolve_search_doc_ids(doc_id=None, doc_ids=None, user_id=None, embedding_model=None):
    resolved_doc_ids = []
    seen = set()

    def add_doc_id(value):
        if value is None:
            return
        parsed = int(value)
        if parsed <= 0:
            return
        if parsed in seen:
            return
        seen.add(parsed)
        resolved_doc_ids.append(parsed)

    add_doc_id(doc_id)
    for item in doc_ids or []:
        add_doc_id(item)

    if resolved_doc_ids and user_id is not None and not documents_belong_to_user(user_id, resolved_doc_ids):
        raise AppError(ERR_DOCUMENT_NOT_FOUND, "document not found", http_status=404)

    if not resolved_doc_ids:
        resolved_doc_ids = list_ready_document_ids(
            user_id=user_id,
            embedding_model=embedding_model,
            limit=1000,
        )

    if not resolved_doc_ids:
        raise AppError(ERR_INDEX_NOT_FOUND, "no ready document index found")

    return resolved_doc_ids


def _load_ready_index_meta(doc_id, current_embedding_model, user_id=None):
    index_meta = get_document_index_by_doc_id(doc_id, user_id=user_id)
    if not index_meta:
        raise AppError(ERR_INDEX_NOT_FOUND, "document index not found: doc_id=%s" % doc_id)

    if index_meta["index_status"] != DocumentIndexStatus.INDEXED or index_meta["index_type"] != "lancedb":
        raise AppError(ERR_INDEX_NOT_FOUND, "document index is not ready: doc_id=%s" % doc_id, http_status=409)

    if index_meta.get("embedding_model") != current_embedding_model:
        raise AppError(
            ERR_INTERNAL_ERROR,
            (
                "document index embedding mismatch: doc_id=%s indexed_with='%s', current='%s'. "
                "Re-ingest the document before querying."
            )
            % (doc_id, index_meta.get("embedding_model"), current_embedding_model),
            http_status=409,
        )

    return index_meta


def search_in_documents(
    query,
    doc_ids=None,
    doc_id=None,
    user_id=None,
    top_k=None,
    candidate_top_k=None,
    track_metric=True,
    relevant_chunk_ids=None,
    relevant_chunk_indexes=None,
):
    """返回指定文档范围内的命中及阶段指标；未指定范围时搜索全部可用的就绪文档。"""
    started_at = time.perf_counter()
    embedding_ms = None
    lancedb_ms = None
    rerank_ms = None
    rerank_meta = {}
    resolved_doc_ids = []
    if RETRIEVAL_RECALL_PROVIDER != "lancedb":
        raise AppError(ERR_INTERNAL_ERROR, "RETRIEVAL_RECALL_PROVIDER must be lancedb", http_status=500)
    recall_provider = RETRIEVAL_RECALL_PROVIDER
    final_top_k = max(1, int(top_k or RETRIEVAL_RERANK_TOP_K))
    configured_candidate_top_k = int(candidate_top_k or RETRIEVAL_DENSE_TOP_K)
    effective_candidate_top_k = (
        max(final_top_k, configured_candidate_top_k)
        if RERANK_ENABLE
        else final_top_k
    )

    try:
        current_embedding_model = get_embedding_model_name()
        resolved_doc_ids = resolve_search_doc_ids(
            doc_id=doc_id,
            doc_ids=doc_ids,
            user_id=user_id,
            embedding_model=current_embedding_model,
        )
        _validate_relevance_scope(resolved_doc_ids, relevant_chunk_ids, relevant_chunk_indexes)
        # 只检索就绪且 embedding 模型匹配的索引，避免不同向量空间混用。
        dimensions = {
            _load_ready_index_meta(resolved_doc_id, current_embedding_model, user_id=user_id)["dimension"]
            for resolved_doc_id in resolved_doc_ids
        }

        embedding_started_at = time.perf_counter()
        query_vector = embed_query(query)
        if dimensions != {len(query_vector)}:
            raise AppError(
                ERR_INTERNAL_ERROR,
                "document index dimension mismatch, rebuild the selected indexes before querying",
                http_status=409,
            )
        embedding_ms = int((time.perf_counter() - embedding_started_at) * 1000)

        lancedb_started_at = time.perf_counter()
        lancedb_hits = search_lancedb_index(
            query_vector=query_vector,
            top_k=effective_candidate_top_k,
            doc_ids=resolved_doc_ids,
        )
        # LanceDB 提供候选和分数，正文始终从 MySQL 补齐，避免索引中的旧正文成为事实来源。
        candidate_hits = _hydrate_lancedb_hits(lancedb_hits, resolved_doc_ids)
        lancedb_ms = int((time.perf_counter() - lancedb_started_at) * 1000)
        _rank_source_hits(candidate_hits, "lancedb_score", "lancedb_rank")

        rerank_started_at = time.perf_counter()
        # 重排是否执行由 reranker 模块按配置决定；保留召回分数和 rank 便于回查。
        result_hits, rerank_meta = rerank_hits(
            query=query,
            hits=candidate_hits,
            final_top_k=final_top_k,
            recall_provider=recall_provider,
        )
        rerank_meta.update(
            {
                "recall_provider": recall_provider,
                "lancedb_candidate_count": len(lancedb_hits),
                "mysql_hydrated_candidate_count": len(candidate_hits),
            }
        )
        rerank_ms = int((time.perf_counter() - rerank_started_at) * 1000)

        eval_metrics = _evaluate_retrieval_hits(
            result_hits,
            top_k=final_top_k,
            relevant_chunk_ids=relevant_chunk_ids,
            relevant_chunk_indexes=relevant_chunk_indexes,
        )

        retrieval_ms = int((time.perf_counter() - started_at) * 1000)
        result = {
            "doc_id": resolved_doc_ids[0] if len(resolved_doc_ids) == 1 else None,
            "doc_ids": resolved_doc_ids,
            "doc_count": len(resolved_doc_ids),
            "query": query,
            "top_k": final_top_k,
            "candidate_top_k": effective_candidate_top_k,
            "hits": result_hits,
            "metrics": {
                "embedding_ms": embedding_ms,
                "lancedb_ms": lancedb_ms,
                "rerank_ms": rerank_ms,
                "retrieval_ms": retrieval_ms,
                "candidate_top_k": effective_candidate_top_k,
                "final_top_k": final_top_k,
                "recall_provider": recall_provider,
                "candidate_count": len(candidate_hits),
                "lancedb_candidate_count": len(lancedb_hits),
                "mysql_hydrated_candidate_count": len(candidate_hits),
                "rerank": rerank_meta,
                **eval_metrics,
            },
        }

        if track_metric:
            record_request_metric(
                request_type="retrieval",
                status="success",
                channel="http",
                doc_id=resolved_doc_ids[0] if len(resolved_doc_ids) == 1 else None,
                top_k=final_top_k,
                retrieval_ms=retrieval_ms,
                embedding_tokens=estimate_text_tokens(query),
                cost_usd=0.0,
                extra={
                    "embedding_ms": embedding_ms,
                    "lancedb_ms": lancedb_ms,
                    "rerank_ms": rerank_ms,
                    "candidate_top_k": effective_candidate_top_k,
                    "final_top_k": final_top_k,
                    "recall_provider": recall_provider,
                    "hit_count": len(result_hits),
                    "candidate_count": len(candidate_hits),
                    "lancedb_candidate_count": len(lancedb_hits),
                    "mysql_hydrated_candidate_count": len(candidate_hits),
                    "doc_ids": resolved_doc_ids,
                    "doc_count": len(resolved_doc_ids),
                    "rerank": rerank_meta,
                    **eval_metrics,
                },
            )

        return result
    except Exception as exc:
        retrieval_ms = int((time.perf_counter() - started_at) * 1000)
        logger.exception(
            "search_in_documents failed doc_ids=%s top_k=%s retrieval_ms=%s",
            resolved_doc_ids or doc_ids or doc_id,
            final_top_k,
            retrieval_ms,
        )
        if track_metric:
            record_request_metric(
                request_type="retrieval",
                status="error",
                channel="http",
                doc_id=resolved_doc_ids[0] if len(resolved_doc_ids) == 1 else None,
                top_k=final_top_k,
                retrieval_ms=retrieval_ms,
                timed_out=is_timeout_error(exc),
                error_message=str(exc),
                extra={
                    "embedding_ms": embedding_ms,
                    "lancedb_ms": lancedb_ms,
                    "rerank_ms": rerank_ms,
                    "candidate_top_k": effective_candidate_top_k,
                    "final_top_k": final_top_k,
                    "recall_provider": recall_provider,
                    "doc_ids": resolved_doc_ids,
                    "doc_count": len(resolved_doc_ids),
                    "rerank": rerank_meta,
                },
            )
        raise
