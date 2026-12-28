"""Measure an existing routing service with labeled local JSONL inputs."""

import argparse
import json
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

from evaluation.client import open_request
from evaluation.common import parse_int_list, positive_float, run_path, write_report

from . import DEFAULT_CASES
from .core import ROUTES
from .data import load_rows
from .evaluate import latency_percentiles, summarize_quality


def response_route(payload: Any) -> str | None:
    if not isinstance(payload, dict) or payload.keys() != {"code", "message", "data"}:
        return None
    if type(payload["code"]) is not int or payload["code"] != 0 or not isinstance(payload["message"], str):
        return None
    data = payload["data"]
    if isinstance(data, dict) and data.keys() == {"route"} and data["route"] in ROUTES:
        return data["route"]
    return None


def timed_route(url: str, row: dict[str, str], timeout: float) -> dict[str, Any]:
    request = Request(
        url, data=json.dumps({"text": row["text"]}).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    status = None
    route = None
    error = None
    finished = None
    started = time.perf_counter()
    try:
        with open_request(request, timeout=timeout) as response:
            status = response.status
            body = response.read()
            finished = time.perf_counter()
    except HTTPError as exc:
        status = exc.code
        error = f"http_{status}"
        exc.close()
    except (TimeoutError, URLError, HTTPException, OSError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        error = "timeout" if isinstance(reason, TimeoutError) else "transport"
    latency_ms = ((finished if finished is not None else time.perf_counter()) - started) * 1000
    if error is None:
        if status != 200:
            error = f"http_{status}"
        else:
            try:
                payload = json.loads(body)
            except (json.JSONDecodeError, UnicodeDecodeError):
                error = "invalid_json"
            else:
                route = response_route(payload)
                if route is None:
                    error = "invalid_response"
    return {
        **row, "expected": row["route"], "route": route,
        "status": status, "error": error, "latency_ms": latency_ms,
    }


def run_case(
    url: str, rows: list[dict[str, str]], concurrency: int, warmup: int, timeout: float,
) -> dict[str, Any]:
    request = partial(timed_route, url, timeout=timeout)
    warmup_rows = [rows[index % len(rows)] for index in range(warmup)]
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        warmup_errors = [record for record in pool.map(request, warmup_rows) if record["error"]]
        started = time.perf_counter()
        records = list(pool.map(request, rows))
        elapsed = time.perf_counter() - started
    successful = [record for record in records if record["error"] is None]
    errors = Counter(record["error"] for record in records if record["error"] is not None)
    statuses = Counter(str(record["status"]) for record in records if record["status"] is not None)
    return {
        "http": {
            "request_count": len(records), "success_count": len(successful),
            "error_count": sum(errors.values()), "errors_by_type": dict(errors),
            "status_counts": dict(statuses), "wall_seconds": elapsed,
            "successful_requests_per_second": len(successful) / elapsed if elapsed > 0 else None,
            **latency_percentiles([record["latency_ms"] for record in successful]),
        },
        "quality": summarize_quality(successful),
        "warmup_errors": warmup_errors,
        "records": records,
    }


def parse_concurrencies(value: str) -> list[int]:
    numbers = parse_int_list(value)
    if len(set(numbers)) != len(numbers):
        raise argparse.ArgumentTypeError("concurrency levels must be unique")
    return numbers


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8001")
    parser.add_argument("--input", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--concurrencies", type=parse_concurrencies, default="1,4,8")
    parser.add_argument("--warmup", type=int, default=5, help="unmeasured requests per concurrency level")
    parser.add_argument("--timeout", type=positive_float, default=30, help="socket timeout in seconds")
    parser.add_argument("--output", type=Path, default=run_path("intent_router", "router-http.json"))
    args = parser.parse_args()
    try:
        base = urlsplit(args.base_url)
        port = base.port
    except ValueError as exc:
        parser.error(f"Invalid --base-url: {exc}")
    if (
        base.scheme not in ("http", "https") or not base.hostname or port == 0
        or base.username is not None or base.query or base.fragment
    ):
        parser.error("--base-url must be an HTTP(S) service URL without credentials, query or fragment")
    if args.warmup < 0:
        parser.error("--warmup must be nonnegative")
    if args.output.exists() or args.output.is_symlink():
        parser.error(f"Refusing to overwrite {args.output}")

    rows = load_rows(args.input)
    url = args.base_url.rstrip("/") + "/route"
    runs = {
        str(concurrency): run_case(url, rows, concurrency, args.warmup, args.timeout)
        for concurrency in args.concurrencies
    }
    report = {
        "base_url": args.base_url, "input": str(args.input), "provisional_labels": args.input.resolve() == DEFAULT_CASES.resolve(),
        "warmup_per_case": args.warmup, "timeout_seconds": args.timeout, "runs": runs,
    }
    write_report(report, args.output)
    print(f"Wrote {args.output}", file=sys.stderr)
    print(json.dumps({name: run["http"] for name, run in runs.items()}, indent=2))
    if any(run["http"]["error_count"] or run["warmup_errors"] for run in runs.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
