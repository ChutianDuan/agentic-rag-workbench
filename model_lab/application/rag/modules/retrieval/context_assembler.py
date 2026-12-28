from typing import Any, Dict, List, Optional, Tuple

from application.rag.modules.retrieval.schemas import RetrievedChunk
from application.rag.core.config import CHAT_MAX_CHUNK_CHARS, CHAT_TOP_K, CHAT_MIN_RETRIEVAL_SCORE


def _safe_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (ValueError, TypeError):
        return None


def normalize_raw_hit(raw_hit: Dict[str, Any], rank: int) -> RetrievedChunk:
    text = (
        raw_hit.get("content")
        or raw_hit.get("text")
        or raw_hit.get("chunk_text")
        or ""
    )
    text = _safe_text(text)

    if len(text) > CHAT_MAX_CHUNK_CHARS:
        text = text[:CHAT_MAX_CHUNK_CHARS] + " ..."

    return RetrievedChunk(
        rank=raw_hit.get("rank") or rank,
        content=text,
        doc_id=raw_hit.get("doc_id"),
        chunk_id=raw_hit.get("chunk_id") or raw_hit.get("id"),
        chunk_index=raw_hit.get("chunk_index", raw_hit.get("seq", raw_hit.get("index"))),
        score=_float_or_none(raw_hit.get("score")),
        lancedb_score=_float_or_none(raw_hit.get("lancedb_score")),
        lancedb_distance=_float_or_none(raw_hit.get("lancedb_distance")),
        rerank_score=_float_or_none(raw_hit.get("rerank_score")),
        lancedb_rank=raw_hit.get("lancedb_rank"),
        original_rank=raw_hit.get("original_rank"),
    )


def normalize_hits(raw_hits: List[Dict[str, Any]]) -> List[RetrievedChunk]:
    chunks: List[RetrievedChunk] = []
    for idx, raw_hit in enumerate(raw_hits, 1):
        chunk = normalize_raw_hit(raw_hit=raw_hit, rank=idx)
        if chunk.content:
            chunks.append(chunk)
    return chunks


def deduplicate_chunks(chunks: List[RetrievedChunk]) -> List[RetrievedChunk]:
    seen = set()
    result: List[RetrievedChunk] = []

    for chunk in chunks:
        key = chunk.content
        if key in seen:
            continue
        seen.add(key)
        result.append(chunk)

    return result


def detect_context_mode(chunks: List[RetrievedChunk]) -> str:
    if not chunks:
        return "no_context"

    first_score = chunks[0].score
    if first_score is not None:
        min_score = CHAT_MIN_RETRIEVAL_SCORE
        if min_score is not None and first_score < min_score:
            return "low_confidence"

    return "normal"


def assemble_context(
    raw_hits: List[Dict[str, Any]],
    max_chunks: Optional[int] = None,
) -> Tuple[List[RetrievedChunk], str]:
    chunks = normalize_hits(raw_hits)
    chunks = deduplicate_chunks(chunks)
    chunks = chunks[: (max_chunks or CHAT_TOP_K)]
    chunks = [chunk.model_copy(update={"rank": rank}) for rank, chunk in enumerate(chunks, 1)]
    mode = detect_context_mode(chunks)
    return chunks, mode
