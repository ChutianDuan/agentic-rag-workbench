"""Measure gateway document ingestion, asynchronous chat and resumable SSE."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import statistics
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import requests
from urllib3.exceptions import ReadTimeoutError

from .common import (
    check_output_paths,
    positive_float,
    positive_int,
    run_path,
    server_root,
    summarize,
    write_json_summary,
)


def configured_gateway_url() -> str:
    return os.getenv("GATEWAY_BASE_URL") or "http://127.0.0.1:8080"


def gateway_headers(gateway_base_url: str) -> dict[str, str]:
    try:
        if gateway_base_url != server_root(configured_gateway_url()):
            return {}
    except ValueError:
        # A valid CLI target can override a malformed environment setting.
        return {}
    key = os.getenv("GATEWAY_API_KEY", "").strip()
    if not key:
        first = os.getenv("GATEWAY_API_KEYS", "").split(",", 1)[0]
        key = first.split("=", 1)[-1].strip()
    header = os.getenv("GATEWAY_API_KEY_HEADER") or "X-API-Key"
    return {header: key} if key else {}


def is_timeout(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, requests.Timeout)):
        return True
    # requests wraps urllib3 read timeouts in ConnectionError while iterating a response.
    if isinstance(exc, requests.ConnectionError) and exc.args:
        return isinstance(exc.args[0], (ReadTimeoutError, TimeoutError))
    return False


def get_json(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
    response = requests.request(
        method, url, timeout=kwargs.pop("timeout", 30), allow_redirects=False, **kwargs
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("code") != 0:
        message = payload.get("message") if isinstance(payload, dict) else None
        raise RuntimeError(message or "invalid API envelope")
    if not isinstance(payload.get("data"), dict):
        raise ValueError("expected an object in API response.data")
    return payload["data"]


def wait_for_task(gateway_base_url: str, task_id: str, timeout_seconds: int) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    while (remaining := deadline - time.monotonic()) > 0:
        status = get_json(
            "GET",
            f"{gateway_base_url}/v1/tasks/{quote(task_id, safe='')}",
            headers=gateway_headers(gateway_base_url),
            timeout=min(10, remaining),
        )
        state = status["state"]
        if state in ("FAILURE", "FAILED", "REVOKED"):
            raise RuntimeError(status.get("error") or f"task {task_id} failed")
        if state == "SUCCESS":
            meta = status.get("meta") or {}
            if child := meta.get("embedding_task_id"):
                if child == task_id:
                    raise ValueError("embedding task refers to itself")
                task_id = child
                continue
            if meta.get("next_stage") == "build_embedding_task":
                raise ValueError("parse task finished without an embedding task ID")
            return meta
        time.sleep(min(0.5, remaining))
    raise TimeoutError(f"task {task_id} timed out after {timeout_seconds}s")


def create_session(gateway_base_url: str, user_id: int, title: str) -> int:
    payload = {"user_id": user_id, "title": title}
    data = get_json(
        "POST",
        f"{gateway_base_url}/v1/sessions",
        headers=gateway_headers(gateway_base_url),
        json=payload,
        timeout=15,
    )
    return int(data["session_id"])


def create_user_message(
    python_base_url: str,
    session_id: int,
    content: str,
) -> int:
    payload = {
        "role": "user",
        "content": content,
        "status": "PENDING",
    }
    data = get_json(
        "POST",
        f"{python_base_url}/internal/sessions/{session_id}/messages",
        json=payload,
        timeout=15,
    )
    return int(data["message_id"])


def upload_and_ingest_document(
    gateway_base_url: str,
    file_path: str,
    user_id: int,
    timeout_seconds: int,
) -> dict[str, Any]:
    started_at = time.perf_counter()
    with open(file_path, "rb") as file_obj:
        payload = get_json(
            "POST",
            f"{gateway_base_url}/v1/documents",
            headers=gateway_headers(gateway_base_url),
            data={"user_id": str(user_id)},
            files={"file": (Path(file_path).name, file_obj)},
            timeout=60,
        )
    task_id = payload["task_id"]
    meta = wait_for_task(gateway_base_url, task_id, timeout_seconds)
    return {
        "doc_id": int(payload["doc_id"]),
        "task_id": task_id,
        "ingest_ready_ms": round((time.perf_counter() - started_at) * 1000, 2),
        "task_meta": meta,
    }


class MonitorSampler:
    def __init__(self, python_base_url: str, interval_seconds: float):
        self.python_base_url = python_base_url.rstrip("/")
        self.interval_seconds = interval_seconds
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.peaks: dict[str, int | None] = dict.fromkeys(
            ("concurrent_sessions", "worker_queue_depth", "active_sse_connections")
        )
        self.sample_count = 0
        self.error_count = 0

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> dict[str, Any]:
        self.stop_event.set()
        self.thread.join()
        return {
            **{f"max_{name}": peak for name, peak in self.peaks.items()},
            "sample_count": self.sample_count,
            "error_count": self.error_count,
        }

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                overview = get_json(
                    "GET",
                    f"{self.python_base_url}/internal/monitor/overview",
                    timeout=10,
                )
                throughput = overview.get("throughput")
                if not isinstance(throughput, dict):
                    raise ValueError("missing monitor throughput")
                values = {name: throughput[name] for name in self.peaks if throughput.get(name) is not None}
                if not values or any(type(value) is not int or value < 0 for value in values.values()):
                    raise ValueError("missing or invalid throughput counters")
                for name, value in values.items():
                    peak = self.peaks[name]
                    self.peaks[name] = value if peak is None else max(peak, value)
                self.sample_count += 1
            except (requests.RequestException, RuntimeError, ValueError, TypeError):
                self.error_count += 1
            self.stop_event.wait(self.interval_seconds)


def run_async_chat_request(
    gateway_base_url: str,
    user_id: int,
    doc_id: int,
    question: str,
    top_k: int,
    timeout_seconds: int,
    index: int,
) -> dict[str, Any]:
    session_id = create_session(gateway_base_url, user_id, f"benchmark-async-{index}")
    started_at = time.perf_counter()
    submit_payload = {
        "doc_id": doc_id,
        "content": question,
        "top_k": top_k,
    }
    submit_resp = get_json(
        "POST",
        f"{gateway_base_url}/v1/sessions/{session_id}/messages",
        headers=gateway_headers(gateway_base_url),
        json=submit_payload,
        timeout=15,
    )
    task_id = submit_resp["task_id"]
    result = {
        "mode": "async",
        "session_id": session_id,
        "message_id": int(submit_resp["message_id"]),
        "task_id": task_id,
    }
    try:
        meta = wait_for_task(gateway_base_url, task_id, timeout_seconds)
    except (requests.RequestException, RuntimeError, TimeoutError, ValueError) as exc:
        return {
            **result,
            "success": False,
            "timed_out": is_timeout(exc),
            "error": str(exc),
        }
    return {
        **result,
        "success": True,
        "client_e2e_latency_ms": round((time.perf_counter() - started_at) * 1000, 2),
        "server_meta": meta,
    }


def read_chat_events(lines: Iterable[str | bytes]) -> Iterator[dict[str, Any]]:
    """Validate complete gateway frames. A truncated terminal frame is not a successful answer."""
    last_id = -1
    event_id = None
    data: list[str] = []
    for raw_line in lines:
        line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
        if line:
            tag, _, value = line.partition(":")
            if tag == "id":
                value = value.strip()
                if event_id is not None or not value.isascii() or not value.isdecimal():
                    raise ValueError("invalid SSE event ID")
                event_id = int(value)
            elif tag == "data":
                data.append(value.removeprefix(" "))
            continue
        if not data and event_id is None:
            continue
        event = json.loads("\n".join(data))
        if not isinstance(event, dict) or not isinstance(event.get("type"), str) or not event["type"]:
            raise ValueError("missing SSE event type")
        if (
            event_id is None
            or event_id <= last_id
            or (event_id == 0 and event["type"] != "gateway_metrics")
            or type(event.get("event_id", event_id)) is not int
            or event.get("event_id", event_id) != event_id
        ):
            raise ValueError("invalid or non-increasing SSE event ID")
        last_id, event_id = event_id, None
        data.clear()
        if event["type"] == "error":
            raise RuntimeError(event.get("message") or "stream error")
        yield event
        if event["type"] == "done":
            return
    raise RuntimeError("stream ended before done")


def run_stream_chat_request(
    python_base_url: str,
    gateway_base_url: str,
    user_id: int,
    doc_id: int,
    question: str,
    top_k: int,
    timeout_seconds: int,
    index: int,
) -> dict[str, Any]:
    session_id = create_session(gateway_base_url, user_id, f"benchmark-stream-{index}")
    user_message_id = create_user_message(python_base_url, session_id, question)
    started_at = time.perf_counter()
    ttft_ms = None
    result = {"mode": "stream", "session_id": session_id, "message_id": user_message_id}
    try:
        with requests.post(
            f"{gateway_base_url}/v1/chat/stream",
            headers=gateway_headers(gateway_base_url),
            allow_redirects=False,
            json={
                "session_id": session_id,
                "doc_id": doc_id,
                "user_message_id": user_message_id,
                "top_k": top_k,
            },
            stream=True,
            timeout=(10, timeout_seconds),
        ) as response:
            response.raise_for_status()

            for event in read_chat_events(response.iter_lines()):
                if event["type"] == "delta" and event.get("delta") and ttft_ms is None:
                    ttft_ms = round((time.perf_counter() - started_at) * 1000, 2)
                if event["type"] == "done":
                    meta = event.get("meta", {})
                    if not isinstance(meta, dict):
                        raise ValueError("invalid SSE done metadata")
                    return {
                        **result,
                        "success": True,
                        "client_ttft_ms": ttft_ms,
                        "client_e2e_latency_ms": round((time.perf_counter() - started_at) * 1000, 2),
                        "server_meta": meta,
                    }
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        return {
            **result,
            "success": False,
            "timed_out": is_timeout(exc),
            "error": str(exc),
        }


def execute_phase(
    request_count: int,
    concurrency: int,
    runner: Callable[[int], dict[str, Any]],
) -> dict[str, Any]:
    if request_count <= 0:
        return {
            "duration_seconds": 0,
            "results": [],
        }

    started_at = time.perf_counter()
    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, concurrency)) as executor:
        futures = [executor.submit(runner, index) for index in range(request_count)]
        for future in concurrent.futures.as_completed(futures):
            try:
                results.append(future.result())
            except (requests.RequestException, RuntimeError, ValueError, KeyError, TimeoutError) as exc:
                results.append({
                    "success": False,
                    "timed_out": is_timeout(exc),
                    "error": str(exc),
                })

    return {
        "duration_seconds": time.perf_counter() - started_at,
        "results": results,
    }


def build_report(
    ingest_result: dict[str, Any] | None,
    async_phase: dict[str, Any],
    stream_phase: dict[str, Any],
    monitor_snapshot: dict[str, Any],
) -> dict[str, Any]:
    async_results = async_phase.get("results") or []
    stream_results = stream_phase.get("results") or []
    all_results = async_results + stream_results
    success_results = [item for item in all_results if item.get("success")]

    def meta(item: dict[str, Any]) -> dict[str, Any]:
        return item.get("server_meta") or {}

    def observations(key: str) -> list[float]:
        values = []
        for item in success_results:
            value = meta(item).get(key)
            if value is not None:
                values.append(float(value))
        return values

    # The service samples before persistence. Client clocks also include queues,
    # network transport and, for asynchronous chat, the polling interval.
    stream_success = [row for row in stream_results if row.get("success")]
    retrieval_values = observations("retrieval_ms")
    citation_values = observations("citation_count")
    prompt_tokens = observations("prompt_tokens")
    completion_tokens = observations("completion_tokens")
    costs = observations("cost_usd")

    timed_out_count = sum(bool(item.get("timed_out")) for item in all_results)
    failed_count = len(all_results) - len(success_results)
    no_context_count = sum(bool(meta(item).get("no_context")) for item in success_results)

    total_duration = (async_phase.get("duration_seconds") or 0) + (stream_phase.get("duration_seconds") or 0)
    qps = round(len(success_results) / total_duration, 3) if total_duration > 0 else 0.0

    return {
        "experience": {
            "ttft_ms": summarize(
                meta(row)["ttft_ms"] for row in stream_success if meta(row).get("ttft_ms") is not None
            ),
            "e2e_latency_ms": summarize(observations("e2e_latency_ms")),
            "client_ttft_ms": summarize(
                row["client_ttft_ms"] for row in stream_success if row.get("client_ttft_ms") is not None
            ),
            "client_e2e_latency_ms": summarize(
                row["client_e2e_latency_ms"] for row in success_results if row.get("client_e2e_latency_ms") is not None
            ),
            "ingest_ready_time_ms": ingest_result.get("ingest_ready_ms") if ingest_result else None,
        },
        "cost": {
            "prompt_tokens_avg": round(statistics.mean(prompt_tokens), 2) if prompt_tokens else None,
            "completion_tokens_avg": round(statistics.mean(completion_tokens), 2) if completion_tokens else None,
            "cost_per_request_usd": round(statistics.mean(costs), 8) if costs else None,
            "cost_per_document_usd": ingest_result.get("task_meta", {}).get("cost_usd") if ingest_result else None,
        },
        "throughput": {
            "qps": qps if all_results else None,
            "concurrent_sessions": monitor_snapshot.get("max_concurrent_sessions"),
            "worker_queue_depth": monitor_snapshot.get("max_worker_queue_depth"),
            "active_sse_connections": monitor_snapshot.get("max_active_sse_connections"),
        },
        "stability_quality": {
            "error_rate": round(failed_count / len(all_results), 4) if all_results else None,
            "timeout_rate": round(timed_out_count / len(all_results), 4) if all_results else None,
            "retrieval_ms": summarize(retrieval_values),
            "citation_count_avg": round(statistics.mean(citation_values), 2) if citation_values else None,
            "no_context_ratio": round(no_context_count / len(success_results), 4) if success_results else None,
        },
        "counts": {
            "async_requests": len(async_results),
            "stream_requests": len(stream_results),
            "successful_requests": len(success_results),
            "failed_requests": failed_count,
            "timed_out_requests": timed_out_count,
        },
        "phases": {
            "async_duration_seconds": async_phase.get("duration_seconds"),
            "stream_duration_seconds": stream_phase.get("duration_seconds"),
        },
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Benchmark ingest / async chat / stream chat metrics.")
    parser.add_argument(
        "--python-base-url", type=server_root, default=os.getenv("PYTHON_BASE_URL") or "http://127.0.0.1:8000"
    )
    parser.add_argument(
        "--gateway-base-url", type=server_root, default=configured_gateway_url(),
        help="gateway root (set GATEWAY_BASE_URL to the same root to send stored gateway credentials)",
    )
    documents = parser.add_mutually_exclusive_group(required=True)
    documents.add_argument("--file", help="upload and index a test document")
    documents.add_argument("--doc-id", type=positive_int, help="reuse an indexed test document")
    parser.add_argument("--user-id", type=positive_int, default=1)
    parser.add_argument("--question", default="这份文档讲了什么？")
    parser.add_argument("--top-k", type=int, choices=range(1, 11), default=3)
    parser.add_argument("--concurrency", type=positive_int, default=3)
    parser.add_argument("--async-requests", type=int, default=6)
    parser.add_argument("--stream-requests", type=int, default=6)
    parser.add_argument("--timeout-seconds", type=positive_int, default=90)
    parser.add_argument("--monitor-interval", type=positive_float, default=0.5)
    parser.add_argument("--output", type=Path, help="default: runs/evaluation/<run>/rag.json")
    args = parser.parse_args(argv)
    if min(args.async_requests, args.stream_requests) < 0:
        parser.error("request counts must be non-negative")
    if not (args.async_requests or args.stream_requests or args.file):
        parser.error("specify a document to upload or request at least one chat")
    args.output = args.output or run_path("evaluation", "rag.json")
    try:
        check_output_paths(args.output)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    python_base_url = args.python_base_url
    gateway_base_url = args.gateway_base_url

    ingest_result = None
    doc_id = args.doc_id
    if doc_id is None:
        ingest_result = upload_and_ingest_document(
            gateway_base_url=gateway_base_url,
            file_path=args.file,
            user_id=args.user_id,
            timeout_seconds=args.timeout_seconds,
        )
        doc_id = ingest_result["doc_id"]

    sampler = MonitorSampler(
        python_base_url=python_base_url,
        interval_seconds=max(0.1, args.monitor_interval),
    )
    sampler.start()

    try:
        async_phase = execute_phase(
            request_count=args.async_requests,
            concurrency=args.concurrency,
            runner=lambda index: run_async_chat_request(
                gateway_base_url=gateway_base_url,
                user_id=args.user_id,
                doc_id=doc_id,
                question=args.question,
                top_k=args.top_k,
                timeout_seconds=args.timeout_seconds,
                index=index,
            ),
        )
        stream_phase = execute_phase(
            request_count=args.stream_requests,
            concurrency=args.concurrency,
            runner=lambda index: run_stream_chat_request(
                python_base_url=python_base_url,
                gateway_base_url=gateway_base_url,
                user_id=args.user_id,
                doc_id=doc_id,
                question=args.question,
                top_k=args.top_k,
                timeout_seconds=args.timeout_seconds,
                index=index,
            ),
        )
    finally:
        monitor_snapshot = sampler.stop()

    report = build_report(
        ingest_result=ingest_result,
        async_phase=async_phase,
        stream_phase=stream_phase,
        monitor_snapshot=monitor_snapshot,
    )
    report["config"] = {
        "user_id": args.user_id,
        "top_k": args.top_k,
        "concurrency": args.concurrency,
        "timeout_seconds": args.timeout_seconds,
        "monitor_interval": sampler.interval_seconds,
    }
    if ingest_result:
        meta = ingest_result["task_meta"]
        report["ingest"] = {
            "timings_ms": meta.get("timings_ms"),
            "chunk_count": meta.get("chunk_count"),
            "embedding_tokens": meta.get("embedding_tokens"),
            "server_ingest_ready_ms": meta.get("ingest_ready_ms"),
        }
    report["doc_id"] = doc_id
    report["monitor_snapshot"] = monitor_snapshot

    return report


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = run_benchmark(args)
        write_json_summary(report, args.output)
        return int(report["counts"]["failed_requests"] > 0)
    except (OSError, RuntimeError, ValueError, KeyError, requests.RequestException) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
