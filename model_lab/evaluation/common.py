"""Shared command-line settings, statistics and report paths."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import secrets
import statistics
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from project_paths import PROJECT_ROOT

RUNS_DIR = PROJECT_ROOT / "runs"
DEFAULT_VLLM_URL = "http://127.0.0.1:9000"


def configured_vllm_url() -> str:
    return os.getenv("VLLM_BASE_URL") or f"http://127.0.0.1:{os.getenv('VLLM_PORT') or '9000'}"


def run_path(group: str, filename: str) -> Path:
    """Return a fresh path. Callers create it only once inputs are valid."""
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return RUNS_DIR / group / f"{stamp}-{secrets.token_hex(3)}" / filename


def percentile(values: Sequence[float], fraction: float) -> float | None:
    """Linear interpolation between ranks, with P95 represented by 0.95."""
    if not 0 <= fraction <= 1:
        raise ValueError("percentile fraction must be between 0 and 1")
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def summarize(values: Iterable[float]) -> dict[str, float | int | None]:
    samples = [value for value in values if math.isfinite(value)]
    return {
        "count": len(samples),
        "mean": statistics.fmean(samples) if samples else None,
        "p50": percentile(samples, 0.50),
        "p95": percentile(samples, 0.95),
        "p99": percentile(samples, 0.99),
        "min": min(samples, default=None),
        "max": max(samples, default=None),
    }


def parse_int_list(value: str) -> list[int]:
    try:
        numbers = [int(item) for item in value.split(",")]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected comma-separated integers") from exc
    if any(number <= 0 for number in numbers):
        raise argparse.ArgumentTypeError("all values must be positive integers")
    return numbers


def positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return number


def positive_float(value: str) -> float:
    number = float(value)
    if number <= 0 or not math.isfinite(number):
        raise argparse.ArgumentTypeError("value must be positive and finite")
    return number


def non_negative_float(value: str) -> float:
    number = float(value)
    if number < 0 or not math.isfinite(number):
        raise argparse.ArgumentTypeError("value must be non-negative and finite")
    return number


def server_root(value: str) -> str:
    """Normalize a server URL or OpenAI API base, without exposing credentials."""
    root = value.strip().rstrip("/")
    parsed = urlsplit(root)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.port == 0
        or parsed.netloc.endswith(":")
        or any(ch.isspace() for ch in root)
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("use a plain HTTP(S) server URL without credentials, query or fragment")
    return root.removesuffix("/v1/chat/completions").removesuffix("/v1")


def add_server_options(parser: argparse.ArgumentParser, *, timeout: int = 600) -> None:
    parser.add_argument(
        "--base-url", default=configured_vllm_url(),
        help=f"vLLM root URL or /v1 API base (VLLM_BASE_URL, default: {DEFAULT_VLLM_URL})",
    )
    parser.add_argument(
        "--model",
        help="served model ID (VLLM_SERVED_MODEL_NAME or first model on the server)",
    )
    parser.add_argument(
        "--api-key",
        help="Bearer token for vLLM (prefer the VLLM_API_KEY environment variable)",
    )
    parser.add_argument("--timeout", type=positive_float, default=timeout)
    parser.add_argument("--temperature", type=non_negative_float, default=0.0)


def parse_server_args(parser: argparse.ArgumentParser, argv: list[str] | None) -> argparse.Namespace:
    """Apply stored vLLM credentials only to the configured service."""
    args = parser.parse_args(argv)
    try:
        args.base_url = server_root(args.base_url)
    except ValueError:
        parser.error("expected an HTTP(S) server URL without credentials, query or fragment")
    try:
        configured = server_root(configured_vllm_url())
    except ValueError:
        # The explicit CLI address is valid. Ignore an unusable environment target.
        return args
    if args.base_url == configured:
        if args.api_key is None:
            args.api_key = os.getenv("VLLM_API_KEY") or None
        if args.model is None:
            args.model = os.getenv("VLLM_SERVED_MODEL_NAME") or None
    return args


def check_output_paths(*paths: Path | None, overwrite: bool = False) -> None:
    targets = [path for path in paths if path is not None]
    if len({path.resolve() for path in targets}) != len(targets):
        raise ValueError("JSON and Markdown report paths must differ")
    for path in targets:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"expected a regular report file: {path}")
        if path.exists() and not overwrite:
            raise ValueError(f"output already exists: {path}; choose a new path")


def write_report(
    report: dict[str, Any],
    json_path: Path,
    markdown_path: Path | None = None,
    markdown: str | None = None,
    *,
    overwrite: bool = False,
) -> None:
    """Check paths again at write time and create new report files exclusively."""
    if (markdown is None) != (markdown_path is None):
        raise ValueError("Markdown content and output path must be supplied together")
    check_output_paths(json_path, markdown_path, overwrite=overwrite)
    content = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    for path, text in ((json_path, content), (markdown_path, markdown)):
        if path is not None and text is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w" if overwrite else "x", encoding="utf-8") as handle:
                handle.write(text)


def write_json_summary(report: dict[str, Any], path: Path) -> None:
    """Archive a compact benchmark summary and keep stdout machine-readable."""
    write_report(report, path)
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    print(f"JSON report: {path}", file=sys.stderr)
