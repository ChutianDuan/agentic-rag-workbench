"""Optional GPU and vLLM Prometheus sampling during a matrix run."""

from __future__ import annotations

import datetime as dt
import math
import re
import statistics
import subprocess
import threading
import time
from typing import Any

from .client import http_text


PROMETHEUS_LINE = re.compile(
    r"^([^\s{]+)(?:\{[^}]*\})?\s+"
    r"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?|NaN|[+-]?Inf)"
    r"(?:\s+\d+)?$"
)


def parse_prometheus(text: str) -> dict[str, list[float]]:
    values: dict[str, list[float]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = PROMETHEUS_LINE.match(line)
        if not match:
            continue
        try:
            value = float(match.group(2))
        except ValueError:
            continue
        if math.isfinite(value):
            values.setdefault(match.group(1), []).append(value)
    return values


def prometheus_value(
    parsed: dict[str, list[float]], name: str, mode: str = "sum"
) -> float | None:
    candidates = (name, name.replace(":", "_"))
    values = next((parsed[item] for item in candidates if item in parsed), [])
    if not values:
        return None
    return max(values) if mode == "max" else sum(values)


def read_vllm_metrics(
    base_url: str, api_key: str | None, timeout: float
) -> dict[str, float | None]:
    parsed = parse_prometheus(http_text(base_url, "/metrics", api_key, timeout))
    return {
        "prompt_tokens_total": prometheus_value(parsed, "vllm:prompt_tokens_total"),
        "prompt_tokens_cached_total": prometheus_value(
            parsed, "vllm:prompt_tokens_cached_total"
        ),
        "generation_tokens_total": prometheus_value(
            parsed, "vllm:generation_tokens_total"
        ),
        "prefill_time_seconds_sum": prometheus_value(
            parsed, "vllm:request_prefill_time_seconds_sum"
        ),
        "decode_time_seconds_sum": prometheus_value(
            parsed, "vllm:request_decode_time_seconds_sum"
        ),
        "prefix_cache_queries_total": prometheus_value(
            parsed, "vllm:prefix_cache_queries_total"
        ),
        "prefix_cache_hits_total": prometheus_value(
            parsed, "vllm:prefix_cache_hits_total"
        ),
        "request_success_total": prometheus_value(
            parsed, "vllm:request_success_total"
        ),
        "active_requests": prometheus_value(
            parsed, "vllm:num_requests_running"
        ),
        "waiting_requests": prometheus_value(
            parsed, "vllm:num_requests_waiting"
        ),
        "kv_cache_usage": prometheus_value(
            parsed, "vllm:kv_cache_usage_perc", mode="max"
        ),
    }


def _gpu_rows(indices: list[int], columns: str) -> list[list[str]]:
    if not indices:
        return []
    query = subprocess.run(
        [
            "nvidia-smi", "-i", ",".join(map(str, indices)), f"--query-gpu={columns}",
            "--format=csv,noheader,nounits",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=3.0,
    )
    return [
        [item.strip() for item in line.split(",")]
        for line in query.stdout.splitlines() if line.strip()
    ]


def read_gpu_sample(gpu_indices: list[int]) -> list[dict[str, Any]]:
    rows = _gpu_rows(gpu_indices, "index,memory.used,memory.total,utilization.gpu")
    return [
        {
            "index": int(index),
            "memory_used_mib": float(used),
            "memory_total_mib": float(total),
            "utilization_percent": float(utilization),
        }
        for index, used, total, utilization in rows
    ]


def gpu_inventory(gpu_indices: list[int]) -> list[dict[str, Any]]:
    rows = _gpu_rows(gpu_indices, "index,name,memory.total,driver_version")
    return [
        {
            "index": int(index),
            "name": name,
            "memory_total_mib": float(total),
            "driver_version": driver,
        }
        for index, name, total, driver in rows
    ]


def counter_delta(
    before: dict[str, float | None],
    after: dict[str, float | None],
    key: str,
) -> float | None:
    start = before.get(key)
    end = after.get(key)
    if start is None or end is None or end < start:
        return None
    return float(end) - float(start)


class CaseMonitor:
    def __init__(
        self,
        case_id: str,
        base_url: str,
        api_key: str | None,
        gpu_indices: list[int],
        interval: float,
    ) -> None:
        self.case_id = case_id
        self.base_url = base_url
        self.api_key = api_key
        self.gpu_indices = gpu_indices
        self.interval = interval
        self.gpu_samples: list[dict[str, Any]] = []
        self.vllm_samples: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.before_metrics: dict[str, float | None] = {}
        self.after_metrics: dict[str, float | None] = {}
        self._started = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _sample(self) -> dict[str, float | None]:
        offset = time.perf_counter() - self._started
        sampled_at = dt.datetime.now(dt.timezone.utc).isoformat()
        try:
            for item in read_gpu_sample(self.gpu_indices):
                item.update(
                    {
                        "case_id": self.case_id,
                        "sampled_at_utc": sampled_at,
                        "offset_seconds": offset,
                    }
                )
                self.gpu_samples.append(item)
        except Exception as exc:
            message = f"GPU monitoring failed: {exc}"
            if message not in self.errors:
                self.errors.append(message)
        try:
            metrics = read_vllm_metrics(
                self.base_url, self.api_key, max(1.0, self.interval * 4)
            )
            self.vllm_samples.append(
                {
                    "case_id": self.case_id,
                    "sampled_at_utc": sampled_at,
                    "offset_seconds": offset,
                    **metrics,
                }
            )
            return metrics
        except Exception as exc:
            message = f"vLLM metrics monitoring failed: {exc}"
            if message not in self.errors:
                self.errors.append(message)
            return {}

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self._sample()

    def start(self) -> None:
        self._started = time.perf_counter()
        self.before_metrics = self._sample()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread:
            self._thread.join()
        self.after_metrics = self._sample()
        return self.summary()

    def summary(self) -> dict[str, Any]:
        gpu_summary: dict[str, dict[str, float]] = {}
        for index in self.gpu_indices:
            samples = [
                item for item in self.gpu_samples if item["index"] == index
            ]
            if not samples:
                continue
            memory = [float(item["memory_used_mib"]) for item in samples]
            utilization = [float(item["utilization_percent"]) for item in samples]
            gpu_summary[str(index)] = {
                "baseline_memory_used_mib": memory[0],
                "average_memory_used_mib": statistics.fmean(memory),
                "peak_memory_used_mib": max(memory),
                "average_utilization_percent": statistics.fmean(utilization),
                "peak_utilization_percent": max(utilization),
            }

        gauge_summary: dict[str, dict[str, float] | None] = {}
        for key in ("active_requests", "waiting_requests", "kv_cache_usage"):
            values = [
                float(item[key])
                for item in self.vllm_samples
                if item.get(key) is not None
            ]
            gauge_summary[key] = (
                {"average": statistics.fmean(values), "peak": max(values)}
                if values
                else None
            )

        deltas = {
            key: counter_delta(self.before_metrics, self.after_metrics, key)
            for key in (
                "prompt_tokens_total",
                "prompt_tokens_cached_total",
                "generation_tokens_total",
                "prefill_time_seconds_sum",
                "decode_time_seconds_sum",
                "prefix_cache_queries_total",
                "prefix_cache_hits_total",
                "request_success_total",
            )
        }
        prompt_tokens = deltas["prompt_tokens_total"]
        cached_tokens = deltas["prompt_tokens_cached_total"]
        prefill_seconds = deltas["prefill_time_seconds_sum"]
        generation_tokens = deltas["generation_tokens_total"]
        decode_seconds = deltas["decode_time_seconds_sum"]
        uncached_prompt_tokens = (
            max(0.0, prompt_tokens - cached_tokens)
            if prompt_tokens is not None and cached_tokens is not None
            else None
        )
        prefill_tps = (
            uncached_prompt_tokens / prefill_seconds
            if uncached_prompt_tokens is not None
            and prefill_seconds is not None
            and prefill_seconds > 0
            else None
        )
        decode_tps = (
            generation_tokens / decode_seconds
            if generation_tokens is not None
            and decode_seconds is not None
            and decode_seconds > 0
            else None
        )
        queries = deltas["prefix_cache_queries_total"]
        hits = deltas["prefix_cache_hits_total"]
        hit_rate = hits / queries if queries and hits is not None else None

        return {
            "gpu": gpu_summary,
            "vllm_gauges": gauge_summary,
            "metric_deltas": deltas,
            "uncached_prompt_tokens": uncached_prompt_tokens,
            "server_prefill_tokens_per_second": prefill_tps,
            "server_decode_tokens_per_second": decode_tps,
            "prefix_cache_hit_rate": hit_rate,
            "errors": self.errors,
            "gpu_samples": self.gpu_samples,
            "vllm_samples": self.vllm_samples,
        }
