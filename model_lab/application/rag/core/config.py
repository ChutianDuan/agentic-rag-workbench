import os
from urllib.parse import quote, urlsplit

from dotenv import load_dotenv

from project_paths import PROJECT_ROOT

load_dotenv(PROJECT_ROOT / ".env")


def _resolve_repo_path(path_value: str) -> str:
    return os.path.abspath(PROJECT_ROOT / path_value)


def _model_base_url(name: str, default: str = "") -> str:
    value = os.getenv(name, "").strip() or default
    if not value:
        return ""
    value = value.rstrip("/")
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.port == 0 or parsed.netloc.endswith(":")
            or any(char.isspace() for char in value) or "?" in value or "#" in value
            or parsed.path.endswith("/chat/completions")
        ):
            raise ValueError
    except ValueError:
        raise ValueError(f"{name} must be an HTTP(S) API base without credentials, query or fragment") from None
    return value


MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = int(os.getenv("MYSQL_PORT", "3306"))
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "ai_app")
MYSQL_USER = os.getenv("MYSQL_USER", "ai_user")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")

REDIS_HOST = os.getenv("REDIS_HOST", "127.0.0.1")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_DB = int(os.getenv("REDIS_DB", "0"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD", "")

APP_HOST = os.getenv("APP_HOST", "127.0.0.1")
APP_PORT = int(os.getenv("APP_PORT", "8000"))

STORAGE_ROOT = _resolve_repo_path(os.getenv("STORAGE_ROOT", "./data"))
UPLOAD_DIR = _resolve_repo_path(os.getenv("UPLOAD_DIR", "./data/uploads"))
MAX_DOCUMENT_SIZE_BYTES = int(os.getenv("MAX_DOCUMENT_SIZE_BYTES", str(100 * 1024 * 1024)))
INGEST_CHUNK_SIZE = int(os.getenv("INGEST_CHUNK_SIZE", "800"))
INGEST_CHUNK_OVERLAP = int(os.getenv("INGEST_CHUNK_OVERLAP", "100"))

REDIS_URL = "redis://{host}:{port}/{db}".format(
    host=REDIS_HOST,
    port=REDIS_PORT,
    db=REDIS_DB,
)

if REDIS_PASSWORD:
    REDIS_URL = "redis://:{password}@{host}:{port}/{db}".format(
        password=quote(REDIS_PASSWORD, safe=""),
        host=REDIS_HOST,
        port=REDIS_PORT,
        db=REDIS_DB,
    )

CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", REDIS_URL)
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", REDIS_URL)
CELERY_POOL = os.getenv("CELERY_POOL", "threads")
CELERY_CONCURRENCY = int(os.getenv("CELERY_CONCURRENCY", "4"))

CHAT_MAX_CHUNK_CHARS = int(os.getenv("CHAT_MAX_CHUNK_CHARS", "1000"))
CHAT_TOP_K = int(os.getenv("CHAT_TOP_K", "5"))
RETRIEVAL_DENSE_TOP_K = int(os.getenv("RETRIEVAL_DENSE_TOP_K", "50"))
RETRIEVAL_RERANK_TOP_K = int(os.getenv("RETRIEVAL_RERANK_TOP_K", "5"))
CHAT_MIN_RETRIEVAL_SCORE = float(os.getenv("CHAT_MIN_RETRIEVAL_SCORE", "0.0"))
RETRIEVAL_RECALL_PROVIDER = os.getenv(
    "RETRIEVAL_RECALL_PROVIDER",
    "lancedb",
).strip().lower()
VECTOR_STORE_PROVIDER = os.getenv("VECTOR_STORE_PROVIDER", "lancedb").strip().lower()
LANCEDB_PATH = _resolve_repo_path(os.getenv("LANCEDB_PATH", "./data/lancedb"))
LANCEDB_TABLE = os.getenv("LANCEDB_TABLE", "chunk_vectors").strip()
STREAM_DELTA_CHARS = int(os.getenv("STREAM_DELTA_CHARS", "20"))

EMBEDDING_PROVIDER = os.getenv("EMBEDDING_PROVIDER", "sentence_transformers")
EMBEDDING_MODEL = os.getenv(
    "EMBEDDING_MODEL",
    "Qwen/Qwen3-Embedding-0.6B",
).strip()
EMBEDDING_BASE_URL = _model_base_url("EMBEDDING_BASE_URL")
EMBEDDING_API_KEY = os.getenv("EMBEDDING_API_KEY", "").strip()
EMBEDDING_TIMEOUT_SECONDS = int(os.getenv("EMBEDDING_TIMEOUT_SECONDS", "60"))
EMBEDDING_BATCH_SIZE = int(os.getenv("EMBEDDING_BATCH_SIZE", "32"))
EMBEDDING_DEVICE = os.getenv("EMBEDDING_DEVICE", "auto").strip()
EMBEDDING_NORMALIZE = os.getenv(
    "EMBEDDING_NORMALIZE",
    "true",
).lower() in ("1", "true", "yes", "on")
if EMBEDDING_PROVIDER == "kalm_local":
    from training.retrieval.common import QUERY_PROMPT as _default_query_prefix
else:
    _default_query_prefix = "Instruct: Given a web search query, retrieve relevant passages that answer the query\\nQuery: "
EMBEDDING_QUERY_PREFIX = os.getenv("EMBEDDING_QUERY_PREFIX", _default_query_prefix)
EMBEDDING_DOCUMENT_PREFIX = os.getenv("EMBEDDING_DOCUMENT_PREFIX", "")

RERANK_ENABLE = os.getenv("RERANK_ENABLE", "true").lower() in (
    "1",
    "true",
    "yes",
    "on",
)
RERANK_PROVIDER = os.getenv("RERANK_PROVIDER", "cross_encoder").strip().lower()
RERANK_MODEL = os.getenv(
    "RERANK_MODEL",
    "Qwen/Qwen3-Reranker-0.6B",
).strip()
RERANK_DEVICE = os.getenv("RERANK_DEVICE", EMBEDDING_DEVICE).strip()
RERANK_BATCH_SIZE = int(os.getenv("RERANK_BATCH_SIZE", "16"))
RERANK_LOCAL_FILES_ONLY = os.getenv(
    "RERANK_LOCAL_FILES_ONLY",
    "false",
).lower() in ("1", "true", "yes", "on")
RERANK_CACHE_DIR = os.getenv("RERANK_CACHE_DIR", "").strip() or None
RERANK_DOWNLOAD_IF_MISSING = os.getenv(
    "RERANK_DOWNLOAD_IF_MISSING",
    "true",
).lower() in ("1", "true", "yes", "on")
RERANK_FALLBACK_TO_RECALL = os.getenv(
    "RERANK_FALLBACK_TO_RECALL",
    "true",
).lower() in ("1", "true", "yes", "on")

LLM_ENABLE = os.getenv("LLM_ENABLE", "true").lower() in ("1", "true", "yes", "on")
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "api")
if LLM_PROVIDER == "api":
    LLM_BASE_URL = _model_base_url("LLM_BASE_URL")
    LLM_MODEL = os.getenv("LLM_MODEL", "").strip()
    LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
elif LLM_PROVIDER == "local":
    _local_server = _model_base_url("VLLM_BASE_URL", f"http://127.0.0.1:{os.getenv('VLLM_PORT') or '9000'}")
    LLM_BASE_URL = _local_server.removesuffix("/v1") + "/v1"
    LLM_MODEL = os.getenv("VLLM_SERVED_MODEL_NAME", "").strip()
    LLM_API_KEY = os.getenv("VLLM_API_KEY", "").strip()
    if LLM_ENABLE and not LLM_MODEL:
        raise ValueError("VLLM_SERVED_MODEL_NAME is required for local generation")
else:
    raise ValueError("LLM_PROVIDER must be api or local")

LLM_TIMEOUT_SECONDS = int(os.getenv("LLM_TIMEOUT_SECONDS", "60"))
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "512"))
LLM_TOKEN_LIMIT_FIELD = (
    os.getenv("LLM_TOKEN_LIMIT_FIELD", "max_tokens").strip() or "max_tokens"
)
LLM_MAX_GENERATION_ROUNDS = int(os.getenv("LLM_MAX_GENERATION_ROUNDS", "3"))
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0.2"))

# Only the same API base can inherit the main model's credential.
ROUTER_LLM_MODEL = os.getenv("ROUTER_LLM_MODEL", "").strip()
ROUTER_LLM_BASE_URL = _model_base_url("ROUTER_LLM_BASE_URL", LLM_BASE_URL)
ROUTER_LLM_API_KEY = os.getenv("ROUTER_LLM_API_KEY", "").strip()
if not ROUTER_LLM_API_KEY and LLM_BASE_URL and ROUTER_LLM_BASE_URL == LLM_BASE_URL:
    ROUTER_LLM_API_KEY = LLM_API_KEY
ROUTER_LLM_TIMEOUT_SECONDS = float(os.getenv("ROUTER_LLM_TIMEOUT_SECONDS", "5"))
ROUTER_LLM_MAX_TOKENS = int(os.getenv("ROUTER_LLM_MAX_TOKENS", "96"))
ROUTER_LLM_TOKEN_LIMIT_FIELD = (
    os.getenv("ROUTER_LLM_TOKEN_LIMIT_FIELD", "").strip() or LLM_TOKEN_LIMIT_FIELD
)


def _optional_float_env(name: str):
    value = os.getenv(name, "").strip()
    if not value:
        return None
    return float(value)


LLM_TOP_P = _optional_float_env("LLM_TOP_P")
LLM_FREQUENCY_PENALTY = _optional_float_env("LLM_FREQUENCY_PENALTY")
LLM_PRESENCE_PENALTY = _optional_float_env("LLM_PRESENCE_PENALTY")
CHAT_ENABLE_MOCK_FALLBACK = os.getenv(
    "CHAT_ENABLE_MOCK_FALLBACK",
    "false",
).lower() in ("1", "true", "yes", "on")

LLM_PROMPT_COST_PER_1K_TOKENS = float(
    os.getenv("LLM_PROMPT_COST_PER_1K_TOKENS", "0"),
)
LLM_COMPLETION_COST_PER_1K_TOKENS = float(
    os.getenv("LLM_COMPLETION_COST_PER_1K_TOKENS", "0"),
)
EMBEDDING_COST_PER_1K_TOKENS = float(
    os.getenv("EMBEDDING_COST_PER_1K_TOKENS", "0"),
)
MONITOR_METRICS_WINDOW_SECONDS = int(
    os.getenv("MONITOR_METRICS_WINDOW_SECONDS", "300"),
)
MONITOR_METRICS_MAX_ROWS = int(
    os.getenv("MONITOR_METRICS_MAX_ROWS", "5000"),
)
MONITOR_GPU_IDS = os.getenv("MONITOR_GPU_IDS", "").strip()
