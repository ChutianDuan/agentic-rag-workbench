"""In-memory single-document recall for the chunking comparison."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

Hit = dict[str, Any]
_TERMS = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+", re.IGNORECASE)


def tokenize(text: str) -> list[str]:
    terms = []
    for token in _TERMS.findall(text.lower()):
        if "\u4e00" <= token[0] <= "\u9fff":
            terms.extend(token)
            terms.extend(token[i : i + 2] for i in range(len(token) - 1))
        else:
            terms.append(token)
    return terms


def bm25_search(
    chunks: list[str], query: str, top_k: int, k1: float = 1.5, b: float = 0.75
) -> list[Hit]:
    """Count Chinese unigrams and adjacent bigrams, including repeated query terms."""
    frequencies = [Counter(tokenize(chunk)) for chunk in chunks]
    lengths = [sum(row.values()) for row in frequencies]
    count = len(chunks)
    if not count or not sum(lengths):
        return []
    mean_length = sum(lengths) / count
    scores = [0.0] * count
    for token, weight in Counter(tokenize(query)).items():
        doc_count = sum(token in row for row in frequencies)
        if not doc_count:
            continue
        idf = math.log1p((count - doc_count + 0.5) / (doc_count + 0.5))
        for index, row in enumerate(frequencies):
            if tf := row[token]:
                norm = k1 * (1 - b + b * lengths[index] / mean_length)
                scores[index] += weight * idf * tf * (k1 + 1) / (tf + norm)
    ranked = sorted(range(count), key=scores.__getitem__, reverse=True)
    return [
        {"chunk_index": i, "score": scores[i], "content": chunks[i]}
        for i in ranked[:top_k] if scores[i] > 0
    ]


def faiss_search(
    chunks: list[str],
    vectors: Any,
    query: Any,
    top_k: int,
    save_prefix: Path | None = None,
) -> list[Hit]:
    """Search [number of chunks, dimension] against one [dimension] query."""
    import faiss
    import numpy as np

    matrix = np.ascontiguousarray(vectors, dtype=np.float32)
    vector = np.ascontiguousarray(query, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[0] != len(chunks) or not matrix.shape[1]:
        raise ValueError("expected one non-empty embedding per chunk")
    if vector.shape != (matrix.shape[1],):
        raise ValueError("query and document dimensions must match")
    if not np.isfinite(matrix).all() or not np.isfinite(vector).all():
        raise ValueError("non-finite embeddings")
    index = faiss.IndexFlatIP(matrix.shape[1])
    index.add(matrix)
    scores, rows = index.search(vector[None, :], min(top_k, len(chunks)))
    if save_prefix is not None:
        # Save only when explicitly requested. The row index is the zero-based chunk index.
        with save_prefix.with_suffix(".faiss").open("xb") as handle:
            handle.write(faiss.serialize_index(index).tobytes())
        with save_prefix.with_suffix(".json").open("x", encoding="utf-8") as handle:
            json.dump(chunks, handle, ensure_ascii=False, indent=2)
    return [
        {"chunk_index": int(i), "score": float(score), "content": chunks[i]}
        for i, score in zip(rows[0], scores[0]) if i >= 0
    ]


def fuse_rrf(bm25: list[Hit], dense: list[Hit], top_k: int, k: int = 60) -> list[Hit]:
    """Fuse by chunk index. BM25 and then dense score break equal rank sums."""
    candidates: dict[int, Hit] = {}
    for source, hits in (("bm25", bm25), ("faiss", dense)):
        for rank, hit in enumerate(hits, 1):
            index = hit["chunk_index"]
            item = candidates.setdefault(index, {
                "chunk_index": index, "score": 0.0, "content": hit["content"],
            })
            if f"{source}_rank" in item:
                continue
            item[f"{source}_rank"] = rank
            item[f"{source}_score"] = hit["score"]
            item["score"] += 1 / (k + rank)
    return sorted(
        candidates.values(),
        key=lambda hit: (hit["score"], hit.get("bm25_score", -math.inf), hit.get("faiss_score", -math.inf)),
        reverse=True,
    )[:top_k]
