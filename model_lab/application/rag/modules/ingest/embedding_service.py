import json
import logging
import os
from functools import lru_cache
from threading import Lock
from typing import Dict, List

import numpy as np
import requests
import torch

from application.rag.core.config import (
    EMBEDDING_API_KEY,
    EMBEDDING_BASE_URL,
    EMBEDDING_BATCH_SIZE,
    EMBEDDING_DEVICE,
    EMBEDDING_DOCUMENT_PREFIX,
    EMBEDDING_MODEL,
    EMBEDDING_NORMALIZE,
    EMBEDDING_PROVIDER,
    EMBEDDING_QUERY_PREFIX,
    EMBEDDING_TIMEOUT_SECONDS,
)
from application.rag.core.error_codes import ERR_INTERNAL_ERROR
from application.rag.core.errors import AppError
from application.rag.shared import http_client
from application.rag.shared.hash_utils import sha256_bytes
from training.retrieval.common import format_doc, format_query, normalize_prefix


logger = logging.getLogger(__name__)
_model = None
_model_lock = Lock()
_KALM_MAX_LENGTH = 256


def _resolve_device() -> str:
    if EMBEDDING_DEVICE and EMBEDDING_DEVICE != "auto":
        return EMBEDDING_DEVICE
    return "cuda:0" if torch.cuda.is_available() else "cpu"


@lru_cache(maxsize=1)
def _kalm_index_id(model_path: str, query_prefix: str, doc_prefix: str, normalize: bool) -> str:
    from training.retrieval.model import embedding_sources

    # The DB column is VARCHAR(128). Include the base and adapter without exposing
    # host paths or rereading multi-GB weight files for each search.
    artifacts = []
    for source in embedding_sources(model_path, local_files_only=True):
        artifacts.append(str(source.resolve()))
        # Sentence Transformers keeps pooling and projection settings in numbered modules.
        for path in sorted([*source.iterdir(), *source.glob("[0-9]*_*/*")]):
            if path.suffix in {".json", ".safetensors", ".bin", ".py", ".txt", ".model"} and path.is_file():
                stat = path.stat()
                artifacts.append((str(path.relative_to(source)), stat.st_size, stat.st_mtime_ns))
    identity = [artifacts, _KALM_MAX_LENGTH, query_prefix, doc_prefix, normalize]
    return "kalm_local:" + sha256_bytes(json.dumps(identity).encode("utf-8"))


def get_embedding_model_name() -> str:
    if EMBEDDING_PROVIDER == "kalm_local":
        try:
            return _kalm_index_id(
                EMBEDDING_MODEL,
                normalize_prefix(EMBEDDING_QUERY_PREFIX),
                normalize_prefix(EMBEDDING_DOCUMENT_PREFIX),
                EMBEDDING_NORMALIZE,
            )
        except (OSError, ValueError) as exc:
            raise AppError(ERR_INTERNAL_ERROR, f"invalid local KaLM model: {exc}", http_status=500) from exc
    if len(EMBEDDING_MODEL) > 128:
        source = json.dumps([EMBEDDING_PROVIDER, EMBEDDING_MODEL]).encode("utf-8")
        return "embedding:" + sha256_bytes(source)
    return EMBEDDING_MODEL


def get_embedding_provider() -> str:
    return EMBEDDING_PROVIDER


def format_document_for_embedding(text: str) -> str:
    return format_doc(text, EMBEDDING_DOCUMENT_PREFIX)


def format_query_for_embedding(text: str) -> str:
    return format_query(text, EMBEDDING_QUERY_PREFIX)


def _l2_normalize(vectors: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(vectors.astype(np.float64), axis=1, keepdims=True)
    norms = np.clip(norms, a_min=1e-12, a_max=None)
    return (vectors / norms).astype(np.float32)


def _embedding_matrix(values, count: int, *, error_status: int) -> np.ndarray:
    try:
        with np.errstate(over="raise", invalid="raise"):
            vectors = np.asarray(values, dtype=np.float32)
    except (TypeError, ValueError, FloatingPointError, OverflowError) as exc:
        raise AppError(ERR_INTERNAL_ERROR, "invalid embedding values", http_status=error_status) from exc
    if vectors.ndim != 2 or len(vectors) != count or not vectors.shape[1] or not np.isfinite(vectors).all():
        raise AppError(ERR_INTERNAL_ERROR, "invalid embedding matrix", http_status=error_status)
    return vectors


def _build_headers() -> Dict[str, str]:
    headers = {
        "Content-Type": "application/json",
    }
    if EMBEDDING_API_KEY:
        headers["Authorization"] = "Bearer %s" % EMBEDDING_API_KEY
    return headers


def _get_sentence_transformer_model():
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        try:
            device = _resolve_device()
            logger.info(
                "initializing embedding model provider=%s model=%s requested_device=%s resolved_device=%s cuda_visible_devices=%s",
                EMBEDDING_PROVIDER,
                EMBEDDING_MODEL,
                EMBEDDING_DEVICE,
                device,
                os.environ.get("CUDA_VISIBLE_DEVICES"),
            )
            if EMBEDDING_PROVIDER == "kalm_local":
                from training.retrieval.model import load_embedding_model

                model = load_embedding_model(
                    EMBEDDING_MODEL,
                    device=device,
                    max_seq_length=_KALM_MAX_LENGTH,
                    local_files_only=True,
                )
            else:
                from sentence_transformers import SentenceTransformer

                model = SentenceTransformer(EMBEDDING_MODEL, device=device)
            model.eval()
            _model = model
        except Exception as exc:
            raise AppError(
                ERR_INTERNAL_ERROR,
                (
                    "failed to initialize embedding model "
                    f"'{EMBEDDING_MODEL}' with provider '{EMBEDDING_PROVIDER}': {exc}"
                ),
                http_status=500,
            ) from exc
    return _model


def _embed_via_sentence_transformers(texts: List[str]) -> np.ndarray:
    model = _get_sentence_transformer_model()
    with torch.no_grad():
        embeddings = model.encode(
            texts,
            batch_size=EMBEDDING_BATCH_SIZE,
            show_progress_bar=False,
            convert_to_numpy=True,
            normalize_embeddings=EMBEDDING_NORMALIZE,
        )
    return _embedding_matrix(embeddings, len(texts), error_status=500)


def _embed_via_openai_compatible(texts: List[str]) -> np.ndarray:
    if not EMBEDDING_BASE_URL:
        raise AppError(
            ERR_INTERNAL_ERROR,
            "EMBEDDING_BASE_URL is not configured for openai_compatible provider",
            http_status=500,
        )

    if not EMBEDDING_MODEL:
        raise AppError(
            ERR_INTERNAL_ERROR,
            "EMBEDDING_MODEL is not configured",
            http_status=500,
        )

    url = EMBEDDING_BASE_URL + "/embeddings"
    payload = {
        "model": EMBEDDING_MODEL,
        "input": texts,
        "encoding_format": "float",
    }

    try:
        response = http_client.post(
            url,
            headers=_build_headers(),
            json=payload,
            timeout=EMBEDDING_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.Timeout:
        raise AppError(ERR_INTERNAL_ERROR, "embedding request timed out", http_status=502) from None
    except requests.RequestException as exc:
        raise AppError(
            ERR_INTERNAL_ERROR,
            f"embedding request failed ({type(exc).__name__})",
            http_status=502,
        ) from None

    if not 200 <= response.status_code < 300:
        raise AppError(
            ERR_INTERNAL_ERROR,
            f"embedding http error status={response.status_code}",
            http_status=502,
        )

    try:
        resp_json = response.json()
    except ValueError:
        raise AppError(ERR_INTERNAL_ERROR, "embedding response is not valid json", http_status=502) from None

    rows = resp_json.get("data") if isinstance(resp_json, dict) else None
    if not isinstance(rows, list) or not all(isinstance(item, dict) for item in rows):
        raise AppError(ERR_INTERNAL_ERROR, "invalid embedding response data", http_status=502)
    if len(rows) != len(texts):
        raise AppError(
            ERR_INTERNAL_ERROR,
            "embedding response count mismatch: expected=%s actual=%s"
            % (len(texts), len(rows)),
            http_status=502,
        )

    # Some compatible servers omit all indices. A partial or duplicate mapping
    # would silently attach embeddings to the wrong chunks.
    if any("index" in row for row in rows):
        indices = [row.get("index") for row in rows]
        if any(type(index) is not int for index in indices) or set(indices) != set(range(len(texts))):
            raise AppError(ERR_INTERNAL_ERROR, "invalid embedding response indices", http_status=502)
        rows = sorted(rows, key=lambda row: row["index"])

    values = [row.get("embedding") for row in rows]
    if not all(isinstance(row, list) and all(type(x) in (int, float) for x in row) for row in values):
        raise AppError(ERR_INTERNAL_ERROR, "invalid embedding values", http_status=502)
    vectors = _embedding_matrix(values, len(texts), error_status=502)
    return _l2_normalize(vectors) if EMBEDDING_NORMALIZE else vectors


def _embed_texts(texts: List[str]) -> np.ndarray:
    if EMBEDDING_PROVIDER in {"sentence_transformers", "kalm_local"}:
        return _embed_via_sentence_transformers(texts)
    if EMBEDDING_PROVIDER == "openai_compatible":
        return _embed_via_openai_compatible(texts)

    raise AppError(
        ERR_INTERNAL_ERROR,
        f"unsupported embedding provider: {EMBEDDING_PROVIDER}",
        http_status=500,
    )


def embed_documents(texts: List[str]) -> np.ndarray:
    if not texts:
        raise ValueError("texts must not be empty")

    payload = [format_document_for_embedding(text) for text in texts]
    return _embed_texts(payload)


def embed_query(text: str) -> np.ndarray:
    if not text or not text.strip():
        raise ValueError("query text must not be empty")

    vector = _embed_texts([format_query_for_embedding(text)])
    return vector[0].astype("float32")
