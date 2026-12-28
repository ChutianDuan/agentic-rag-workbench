"""监控查询与业务写入隔离。所有用例都不依赖运行中的数据库或 Worker。"""

import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from application.rag.modules.monitor import request_metrics, service


def test_dashboard_counts_documents_and_chunks_independently(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.row_factory = lambda cursor, row: dict(zip((col[0] for col in cursor.description), row))
    db.executescript("""
        CREATE TABLE documents(id INTEGER, index_status TEXT);
        CREATE TABLE doc_chunks(id INTEGER, doc_id INTEGER);
        CREATE TABLE tasks(state TEXT);
        INSERT INTO documents VALUES (1, 'indexed'), (2, 'parsed');
        INSERT INTO doc_chunks VALUES (1, 1), (2, 1), (3, 2);
        INSERT INTO tasks VALUES ('STARTED'), ('PENDING'), ('SUCCESS'), ('FAILURE');
    """)
    monkeypatch.setattr(service, "get_mysql_connection", lambda: SimpleNamespace(
        cursor=lambda: closing(db.cursor()), close=db.close,
    ))
    assert service._query_dashboard_counts() == {
        "queue": {"pending": 1, "running": 1, "failed": 1},
        "rag": {"documents_ready": 1, "total_chunks": 3},
    }


@pytest.mark.parametrize("failure", ["connect", "execute", "close"])
def test_metric_storage_failure_is_nonfatal_and_retryable(monkeypatch, failure):
    monkeypatch.setattr(request_metrics, "_metrics_table_enabled", True)
    conn = MagicMock()
    cursor = conn.return_value.cursor.return_value.__enter__.return_value
    monkeypatch.setattr(request_metrics, "get_mysql_connection", conn)
    if failure == "connect":
        conn.side_effect = ConnectionError("unavailable")
    elif failure == "execute":
        cursor.execute.side_effect = ConnectionError("write failed")
    else:
        conn.return_value.close.side_effect = ConnectionError("close failed")
    request_metrics.record_request_metric(request_type="chat_stream", status="success")
    assert request_metrics.list_request_metrics() == []
    assert conn.call_count == 2
    assert conn.return_value.close.call_count == (0 if failure == "connect" else 2)
    assert request_metrics._metrics_table_enabled is True


def test_threads_worker_stats_are_already_a_liveness_reply(monkeypatch):
    control = Mock()
    control.inspect.return_value.stats.return_value = {
        "worker1": {"pool": {"max-concurrency": 2, "threads": 1}},
        "worker2": {"pool": {"max-concurrency": 3, "threads": 0}},
    }
    control.ping.return_value = []
    monkeypatch.setattr(service, "celery_app", SimpleNamespace(control=control))
    stats = service._worker_stats()
    assert stats["ok"] is True
    assert stats["count"] == 2
    assert stats["concurrency_observed"] == 5
    control.ping.assert_not_called()


@pytest.mark.parametrize("stats", [None, {"worker1": {"error": "unsupported"}}, TimeoutError()])
@pytest.mark.parametrize("ping_received", [False, True])
def test_worker_ping_fallback(monkeypatch, stats, ping_received):
    control = Mock()
    control.inspect.return_value.stats.side_effect = [stats]
    control.ping.return_value = [{"worker1": {"ok": "pong"}}] if ping_received else []
    monkeypatch.setattr(service, "celery_app", SimpleNamespace(control=control))
    result = service._worker_stats()
    assert result["ok"] is ping_received
    assert result["count"] == int(ping_received)
    assert result["concurrency_observed"] is None


def test_overview_is_available_during_database_and_worker_outages(monkeypatch):
    def unavailable():
        raise ConnectionError("offline")

    control = Mock()
    control.inspect.side_effect = TimeoutError()
    control.ping.side_effect = TimeoutError()
    monkeypatch.setattr(service, "celery_app", SimpleNamespace(control=control))
    monkeypatch.setattr(service, "get_mysql_connection", unavailable)
    monkeypatch.setattr(request_metrics, "get_mysql_connection", unavailable)
    monkeypatch.setattr(service, "_redis_ok", lambda: True)
    monkeypatch.setattr(service, "_get_system_metrics", lambda: {})
    monkeypatch.setattr(service, "_get_gpu_metrics", lambda scope: [])
    overview = service.get_monitor_overview()
    assert overview["services"]["mysql"] == "error"
    assert overview["services"]["worker"] == "error"
    assert overview["services"]["redis"] == "ok"
    assert overview["queue"]["worker_count"] == 0
    assert overview["samples"]["total"] == 0
    assert overview["latency"]["ttft_ms"] is None


def test_metric_windows_keep_chat_quality_and_error_denominators_separate(monkeypatch):
    rows = [
        {"request_type": "chat_stream", "status": "success", "ttft_ms": 0,
         "e2e_latency_ms": 100, "no_context": True, "retrieval_ms": 20},
        {"request_type": "chat_async", "status": "success", "e2e_latency_ms": 200},
        {"request_type": "chat_stream", "status": "error", "timed_out": True,
         "ttft_ms": 600, "e2e_latency_ms": 900, "retrieval_ms": 80},
        {"request_type": "retrieval", "status": "success",
         "extra": {"recall_at_k": 0, "ndcg": 0, "mrr": 0}},
        {"request_type": "ingest", "status": "error"},
    ]
    monkeypatch.setattr(request_metrics, "list_request_metrics", lambda **kw: rows)
    summary = request_metrics.summarize_request_metrics(window_seconds=300)
    assert summary["samples"] == {"total": 5, "chat": 3, "ingest": 1}
    assert summary["throughput"]["qps"] == 0.01
    assert summary["experience"]["ttft_ms"]["p95"] == 0
    assert summary["experience"]["e2e_latency_ms"]["p95"] == 195
    quality = summary["quality"]
    assert quality["error_rate"] == 0.4
    assert quality["timeout_rate"] == 0.2
    assert quality["no_context_ratio"] == 0.5
    assert quality["retrieval_ms"]["p50"] == 50
    assert quality["retrieval_eval_samples"] == 1
    assert quality["recall_at_k_avg"] == 0
