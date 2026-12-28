"""Compare streaming and nonstreaming chat completions for one fixed prompt."""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .client import read_assistant_content, read_completion, redact, request_server
from .common import (
    check_output_paths,
    configured_vllm_url,
    non_negative_float,
    positive_float,
    positive_int,
    run_path,
    server_root,
    summarize,
    write_json_summary,
)


def chat_endpoint(base_url: str) -> str:
    value = base_url.strip().rstrip("/")
    server_root(value)  # Validate all endpoints, including custom API prefixes.
    if value.endswith("/chat/completions"):
        return value
    if not urlsplit(value).path:
        value += "/v1"
    return value + "/chat/completions"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("stream", "nonstream", "both"), default="both")
    parser.add_argument("--requests", type=positive_int, default=2, help="request count per mode")
    parser.add_argument("--concurrency", type=positive_int, default=1)
    parser.add_argument("--base-url", help="server, API base or full chat endpoint")
    parser.add_argument("--model")
    parser.add_argument("--api-key", help="override the selected endpoint's bearer token")
    parser.add_argument("--prompt", default="请简要介绍 Transformer、Self-Attention、KV Cache 和 MoE。")
    parser.add_argument("--max-tokens", type=positive_int, default=256)
    parser.add_argument("--temperature", type=non_negative_float, default=0.0)
    parser.add_argument("--timeout", type=positive_float, default=300)
    parser.add_argument("--output", type=Path, help="default: runs/evaluation/<run>/chat.json")
    args = parser.parse_args(argv)
    try:
        local = configured_vllm_url()
        remote = os.getenv("LLM_BASE_URL")
        prefer_local = os.getenv("VLLM_BASE_URL") or not remote
        provider = os.getenv("LLM_PROVIDER", "local" if prefer_local else "api")
        if provider not in {"api", "local"}:
            parser.error("LLM_PROVIDER must be api or local")
        base = args.base_url or (remote if provider == "api" else local)
        if not base:
            parser.error("set LLM_BASE_URL for API mode or pass --base-url")
        args.endpoint = chat_endpoint(base)
        # When both targets share a URL, prefer the selected provider's credential.
        targets = [
            (local, "VLLM_SERVED_MODEL_NAME", "VLLM_API_KEY"),
            (remote, "LLM_MODEL", "LLM_API_KEY"),
        ]
        if provider == "api":
            targets.reverse()
        for url, model_name, key_name in targets:
            try:
                matches = url and args.endpoint == chat_endpoint(url)
            except ValueError:
                continue
            if matches:
                args.model = args.model or os.getenv(model_name)
                if args.api_key is None:
                    args.api_key = os.getenv(key_name)
                break
    except ValueError:
        parser.error("expected an HTTP(S) API base without credentials, query or fragment")
    try:
        args.output = args.output or run_path("evaluation", "chat.json")
        check_output_paths(args.output)
    except ValueError as exc:
        parser.error(str(exc))
    if not args.model or not args.model.strip():
        parser.error("set --model or configure the selected endpoint's model name")
    return args


def measure_request(args: argparse.Namespace, stream: bool) -> dict[str, Any]:
    payload = {
        "model": args.model,
        "messages": [{"role": "user", "content": args.prompt}],
        "max_tokens": args.max_tokens,
        "temperature": args.temperature,
        "stream": stream,
    }
    if stream:
        payload["stream_options"] = {"include_usage": True}
    url = urlsplit(args.endpoint)
    origin = f"{url.scheme}://{url.netloc}"
    started = time.perf_counter()
    try:
        with request_server(origin, url.path, args.api_key, args.timeout, payload) as response:
            if stream:
                output = read_completion(response, started)
                content = output["content_text"]
                latency = output["latency_seconds"]
                usage = output["usage"]
            else:
                output = json.load(response)
                latency = time.perf_counter() - started
                content = read_assistant_content(output)
                usage = output.get("usage")
        if not content.strip():
            raise ValueError("no assistant content")
        tokens = usage.get("completion_tokens") if isinstance(usage, dict) else None
        if tokens is not None and (type(tokens) is not int or tokens < 0):
            raise ValueError("invalid completion_tokens in usage")
        return {
            "latency_seconds": latency,
            "ttft_seconds": output["ttft_seconds"] if stream else None,
            "ttfc_seconds": output["ttfc_seconds"] if stream else None,
            "decode_tokens_per_second": output["decode_tokens_per_second"] if stream else None,
            "completion_tokens": tokens,
            "response_chars": len(content),
        }
    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
        return {"error": redact(str(exc), args.api_key)[:500]}


def run_phase(args: argparse.Namespace, mode: str) -> dict[str, Any]:
    started = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(args.concurrency, args.requests)) as pool:
        results = list(pool.map(lambda _: measure_request(args, mode == "stream"), range(args.requests)))
    duration = time.perf_counter() - started
    successful = [row for row in results if "error" not in row]
    fields = ["latency_seconds", "completion_tokens", "response_chars"]
    if mode == "stream":
        fields.extend(("ttft_seconds", "ttfc_seconds", "decode_tokens_per_second"))
    return {
        "mode": mode,
        "request_count": len(results),
        "success_count": len(successful),
        "success_rate": len(successful) / len(results),
        "wall_seconds": duration,
        "requests_per_second": len(successful) / duration if duration else None,
        **{
            field: summarize(row[field] for row in successful if row[field] is not None)
            for field in fields
        },
        "errors": [row["error"] for row in results if "error" in row][:10],
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    modes = ("nonstream", "stream") if args.mode == "both" else (args.mode,)
    try:
        phases = [run_phase(args, mode) for mode in modes]
        total = sum(phase["request_count"] for phase in phases)
        successful = sum(phase["success_count"] for phase in phases)
        report = {
            "config": {
                "endpoint": args.endpoint, "model": args.model, "mode": args.mode,
                "requests_per_mode": args.requests, "concurrency": args.concurrency,
                "max_tokens": args.max_tokens, "temperature": args.temperature,
                "timeout_seconds": args.timeout, "api_key_configured": bool(args.api_key),
            },
            "summary": {
                "total_requests": total,
                "successful_requests": successful,
                "failed_requests": total - successful,
                "success_rate": successful / total,
            },
            "phases": phases,
        }
        write_json_summary(report, args.output)
        return int(total != successful)
    except (OSError, ValueError) as exc:
        print(f"error: {redact(str(exc), args.api_key)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
