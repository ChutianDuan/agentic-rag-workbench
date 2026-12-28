import os
import shutil
import subprocess
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from application.rag.core.config import (
    CELERY_CONCURRENCY,
    CELERY_POOL,
    LLM_BASE_URL,
    LLM_ENABLE,
    MAX_DOCUMENT_SIZE_BYTES,
    MONITOR_GPU_IDS,
    MONITOR_METRICS_MAX_ROWS,
    MONITOR_METRICS_WINDOW_SECONDS,
    STORAGE_ROOT,
)
from application.rag.infra.mysql import get_mysql_connection
from application.rag.infra.redis_client import get_redis_client
from application.rag.modules.monitor.request_metrics import summarize_request_metrics
from application.rag.tasks.celery_app import celery_app


def _safe_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_int(value: Any) -> Optional[int]:
    try:
        if isinstance(value, list):
            return len(value)
        return int(value)
    except (TypeError, ValueError):
        return None


def _service_state(ok: Optional[bool]) -> str:
    if ok is True:
        return "ok"
    if ok is False:
        return "error"
    return "unknown"


def _env_truthy(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _parse_gpu_id_list(value: Optional[str]) -> Optional[List[int]]:
    if value is None:
        return None

    raw_value = value.strip()
    if not raw_value:
        return None

    gpu_ids: List[int] = []
    for item in raw_value.split(","):
        token = item.strip()
        if not token:
            continue
        if token.startswith("cuda:"):
            token = token.split(":", 1)[1]
        try:
            gpu_id = int(token)
        except ValueError:
            continue
        if gpu_id >= 0 and gpu_id not in gpu_ids:
            gpu_ids.append(gpu_id)
    return gpu_ids


def _env_value(name: str) -> Optional[str]:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return None
    return value


def _collect_gpu_ids_from_env(
    env_names: List[str],
    disabled: bool = False,
) -> List[int]:
    if disabled:
        return []

    gpu_ids: List[int] = []
    for env_name in env_names:
        for gpu_id in _parse_gpu_id_list(_env_value(env_name)) or []:
            if gpu_id not in gpu_ids:
                gpu_ids.append(gpu_id)
    return gpu_ids


def _resolve_monitor_gpu_scope() -> Dict[str, Any]:
    explicit_value = MONITOR_GPU_IDS.strip()
    explicit_normalized = explicit_value.lower()
    if explicit_normalized in ("all", "*"):
        return {
            "ids": None,
            "source": "MONITOR_GPU_IDS",
            "filtered": False,
        }
    if explicit_normalized in ("none", "off", "false", "disabled", "-1"):
        return {
            "ids": [],
            "source": "MONITOR_GPU_IDS",
            "filtered": True,
        }

    explicit_gpu_ids = _parse_gpu_id_list(explicit_value)
    if explicit_value:
        return {
            "ids": explicit_gpu_ids or [],
            "source": "MONITOR_GPU_IDS",
            "filtered": True,
        }

    python_disabled = _env_truthy(os.getenv("PYTHON_DISABLE_CUDA"))
    api_disable_value = _env_value("API_DISABLE_CUDA")
    worker_disable_value = _env_value("WORKER_DISABLE_CUDA")
    api_disabled = (
        _env_truthy(api_disable_value)
        if api_disable_value is not None
        else python_disabled
    )
    worker_disabled = (
        _env_truthy(worker_disable_value)
        if worker_disable_value is not None
        else python_disabled
    )

    gpu_ids: List[int] = []
    for gpu_id in _collect_gpu_ids_from_env(["VLLM_CUDA_VISIBLE_DEVICES"]):
        if gpu_id not in gpu_ids:
            gpu_ids.append(gpu_id)
    for gpu_id in _collect_gpu_ids_from_env(
        ["API_CUDA_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES"],
        disabled=api_disabled,
    ):
        if gpu_id not in gpu_ids:
            gpu_ids.append(gpu_id)
    for gpu_id in _collect_gpu_ids_from_env(
        ["WORKER_CUDA_VISIBLE_DEVICES"],
        disabled=worker_disabled,
    ):
        if gpu_id not in gpu_ids:
            gpu_ids.append(gpu_id)
    for gpu_id in _collect_gpu_ids_from_env(
        ["PYTHON_CUDA_VISIBLE_DEVICES"],
        disabled=python_disabled,
    ):
        if gpu_id not in gpu_ids:
            gpu_ids.append(gpu_id)

    if gpu_ids:
        return {
            "ids": gpu_ids,
            "source": "service_cuda_env",
            "filtered": True,
        }

    return {
        "ids": None,
        "source": "all",
        "filtered": False,
    }


def _get_system_metrics() -> Dict[str, Optional[float]]:
    try:
        import psutil
    except Exception:
        return {
            "cpu_percent": None,
            "memory_percent": None,
            "memory_used_gb": None,
            "memory_total_gb": None,
            "disk_percent": None,
            "network_rx_kbps": None,
            "network_tx_kbps": None,
        }

    memory = psutil.virtual_memory()
    disk_path = STORAGE_ROOT if os.path.exists(STORAGE_ROOT) else os.getcwd()
    disk = psutil.disk_usage(disk_path)

    return {
        "cpu_percent": psutil.cpu_percent(interval=0.05),
        "memory_percent": memory.percent,
        "memory_used_gb": round(memory.used / (1024 ** 3), 2),
        "memory_total_gb": round(memory.total / (1024 ** 3), 2),
        "disk_percent": disk.percent,
        "network_rx_kbps": None,
        "network_tx_kbps": None,
    }


def _get_gpu_metrics(scope: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not shutil.which("nvidia-smi"):
        return []

    command = [
        "nvidia-smi",
        "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu",
        "--format=csv,noheader,nounits",
    ]

    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=2)
    except Exception:
        return []

    selected_ids = scope.get("ids")
    selected_id_set = set(selected_ids) if selected_ids is not None else None
    gpus = []
    for line in result.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 6:
            continue
        gpu_id = int(_safe_float(parts[0]) or 0)
        if selected_id_set is not None and gpu_id not in selected_id_set:
            continue
        gpus.append({
            "id": gpu_id,
            "name": parts[1],
            "util_percent": _safe_float(parts[2]),
            "memory_used_mb": _safe_float(parts[3]),
            "memory_total_mb": _safe_float(parts[4]),
            "temperature": _safe_float(parts[5]),
        })
    return gpus


def _mysql_ok() -> bool:
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 AS ok")
            row = cursor.fetchone()
            return row and row["ok"] == 1
    finally:
        conn.close()


def _redis_ok() -> bool:
    client = get_redis_client()
    return bool(client.ping())


def _worker_stats() -> Dict[str, Any]:
    # stats 是 Worker 的实时回复。仅在没有有效回复时再 ping，避免第二次广播
    # 超时把已经返回并发数的在线 Worker 误判为离线。
    try:
        stats = celery_app.control.inspect(timeout=0.5).stats() or {}
    except Exception:
        stats = {}
    workers = [item for item in stats.values() if isinstance(item, dict) and "error" not in item]
    observed_concurrency = 0
    for worker in workers:
        pool = worker.get("pool") or {}
        observed_concurrency += _safe_int(
            pool.get("max-concurrency") or pool.get("max_concurrency") or pool.get("processes")
        ) or 0

    count = len(workers)
    if not count:
        replies = celery_app.control.ping(timeout=0.5) or []
        count = sum(1 for reply in replies for status in reply.values() if status.get("ok"))

    return {
        "ok": count > 0,
        "count": count,
        "concurrency_configured": CELERY_CONCURRENCY,
        "concurrency_observed": observed_concurrency or None,
        "pool": CELERY_POOL,
    }


def _query_dashboard_counts() -> Dict[str, Any]:
    result = {
        "queue": {"pending": 0, "running": 0, "failed": 0},
        "rag": {"documents_ready": 0, "total_chunks": 0},
    }

    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    SUM(state='PENDING') AS pending,
                    SUM(state IN ('STARTED', 'PROGRESS')) AS running,
                    SUM(state IN ('FAILURE', 'FAILED')) AS failed
                FROM tasks
                """
            )
            task_row = cursor.fetchone() or {}
            result["queue"] = {
                "pending": int(task_row.get("pending") or 0),
                "running": int(task_row.get("running") or 0),
                "failed": int(task_row.get("failed") or 0),
            }

            cursor.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM documents WHERE index_status='indexed') AS documents_ready,
                    (SELECT COUNT(*) FROM doc_chunks) AS total_chunks
                """
            )
            rag_row = cursor.fetchone() or {}
            result["rag"] = {
                "documents_ready": int(rag_row.get("documents_ready") or 0),
                "total_chunks": int(rag_row.get("total_chunks") or 0),
            }
    finally:
        conn.close()

    return result


def get_monitor_overview() -> Dict[str, Any]:
    started_at = time.perf_counter()
    mysql_ok: Optional[bool] = None
    redis_ok: Optional[bool] = None
    worker_ok: Optional[bool] = None
    worker_count = 0
    worker_concurrency_configured = CELERY_CONCURRENCY
    worker_concurrency_observed = None
    worker_pool = CELERY_POOL

    try:
        mysql_ok = _mysql_ok()
    except Exception:
        mysql_ok = False

    try:
        redis_ok = _redis_ok()
    except Exception:
        redis_ok = False

    try:
        worker_info = _worker_stats()
        worker_ok = worker_info["ok"]
        worker_count = worker_info["count"]
        worker_concurrency_configured = worker_info["concurrency_configured"]
        worker_concurrency_observed = worker_info["concurrency_observed"]
        worker_pool = worker_info["pool"]
    except Exception:
        worker_ok = False
        worker_count = 0

    try:
        counts = _query_dashboard_counts() if mysql_ok else {
            "queue": {"pending": 0, "running": 0, "failed": 0},
            "rag": {"documents_ready": 0, "total_chunks": 0},
        }
    except Exception:
        counts = {
            "queue": {"pending": 0, "running": 0, "failed": 0},
            "rag": {"documents_ready": 0, "total_chunks": 0},
        }

    metric_summary = summarize_request_metrics(
        window_seconds=MONITOR_METRICS_WINDOW_SECONDS,
        limit=MONITOR_METRICS_MAX_ROWS,
    )
    throughput = metric_summary.get("throughput") or {}
    throughput["worker_queue_depth"] = counts["queue"]["pending"] + counts["queue"]["running"]
    throughput["celery_concurrency_configured"] = worker_concurrency_configured
    throughput["celery_concurrency_observed"] = worker_concurrency_observed
    throughput["celery_pool"] = worker_pool
    experience = metric_summary.get("experience") or {}
    ingest = metric_summary.get("ingest") or {}
    quality = metric_summary.get("quality") or {}

    latency_ms = int((time.perf_counter() - started_at) * 1000)
    llm_state = "ok" if LLM_ENABLE and LLM_BASE_URL else "unknown"
    gpu_scope = _resolve_monitor_gpu_scope()

    return {
        "system": _get_system_metrics(),
        "gpu": _get_gpu_metrics(gpu_scope),
        "gpu_scope": gpu_scope,
        "services": {
            "mysql": _service_state(mysql_ok),
            "redis": _service_state(redis_ok),
            "worker": _service_state(worker_ok),
            "llm": llm_state,
            "embedding": "unknown",
            "api": "ok",
        },
        "queue": {
            **counts["queue"],
            "worker_count": worker_count,
            "worker_concurrency_configured": worker_concurrency_configured,
            "worker_concurrency_observed": worker_concurrency_observed,
        },
        "latency": {
            "api_ms": latency_ms,
            "ttft_ms": (experience.get("ttft_ms") or {}).get("p50"),
            "chat_ms": (experience.get("e2e_latency_ms") or {}).get("p50"),
            "response_ms": (experience.get("e2e_latency_ms") or {}).get("p50"),
            "retrieval_ms": (quality.get("retrieval_ms") or {}).get("p50"),
            "lancedb_ms": (quality.get("lancedb_ms") or {}).get("p50"),
            "ingest_ms": (experience.get("ingest_ready_ms") or {}).get("p50"),
            "document_parse_ms": (ingest.get("document_parse_ms") or {}).get("p50"),
        },
        "rag": {
            **counts["rag"],
            "max_document_size_bytes": MAX_DOCUMENT_SIZE_BYTES,
        },
        "ingest": ingest,
        "experience": experience,
        "cost": metric_summary.get("cost") or {},
        "throughput": throughput,
        "quality": quality,
        "samples": metric_summary.get("samples") or {},
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
