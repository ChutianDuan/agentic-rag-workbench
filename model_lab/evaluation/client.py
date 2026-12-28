"""Small OpenAI-compatible HTTP client and client-side SSE measurements."""

from __future__ import annotations

import http.client
import json
import math
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from .common import server_root


class ServerError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


def redact(message: str, api_key: str | None) -> str:
    return message.replace(api_key, "***") if api_key else message


def is_loopback_endpoint(url: str) -> bool:
    return urlsplit(url).hostname in {"localhost", "127.0.0.1", "::1"}


def open_request(request: urllib.request.Request, timeout: float) -> Any:
    if is_loopback_endpoint(request.full_url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            request, timeout=timeout
        )
    return urllib.request.urlopen(request, timeout=timeout)


def request_server(
    base_url: str,
    path: str,
    api_key: str | None,
    timeout: float,
    payload: dict[str, Any] | None = None,
) -> Any:
    request = urllib.request.Request(
        server_root(base_url) + path,
        data=None if payload is None else json.dumps(payload, allow_nan=False).encode(),
        headers={"Content-Type": "application/json"},
    )
    if api_key:
        request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    try:
        return open_request(request, timeout)
    except urllib.error.HTTPError as exc:
        with exc:
            body = exc.read(4096).decode("utf-8", errors="replace")
            raise ServerError(exc.code, redact(body or str(exc.reason), api_key)[:1000]) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"cannot reach {request.full_url}: {exc.reason}") from exc


def http_text(
    base_url: str,
    path: str,
    api_key: str | None,
    timeout: float,
    payload: dict[str, Any] | None = None,
) -> str:
    try:
        with request_server(base_url, path, api_key, timeout, payload) as response:
            return response.read().decode("utf-8")
    except http.client.HTTPException as exc:
        raise RuntimeError(f"invalid HTTP response: {exc}") from exc


def http_json(
    base_url: str,
    path: str,
    api_key: str | None,
    timeout: float,
    payload: dict[str, Any] | None = None,
) -> Any:
    text = http_text(base_url, path, api_key, timeout, payload)
    return json.loads(text) if text.strip() else None


def model_ids(response: Any) -> list[str]:
    models = response.get("data") if isinstance(response, dict) else None
    if not isinstance(models, list):
        raise ValueError("/v1/models returned an invalid model list")
    return [
        item["id"]
        for item in models
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
    ]


def probe_server(
    base_url: str, api_key: str | None, timeout: float
) -> tuple[list[str], Any]:
    http_text(base_url, "/health", api_key, timeout)
    models = model_ids(http_json(base_url, "/v1/models", api_key, timeout))
    if not models:
        raise RuntimeError("/v1/models returned no served models")
    version = http_json(base_url, "/version", api_key, timeout)
    return models, version.get("version") if isinstance(version, dict) else version


def read_assistant_content(response: Any) -> str:
    """Require a real assistant response for a non-streaming chat request."""
    choices = response.get("choices") if isinstance(response, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("missing choices in chat completion")
    choice = choices[0]
    if response.get("error") is not None or choice.get("finish_reason") in ("error", "abort", "aborted", "failed"):
        raise ValueError("generation failed")
    message = choice.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ValueError("no assistant content")
    return content


def parse_sse_line(line: str | bytes) -> tuple[dict[str, Any] | None, bool]:
    """Read one OpenAI data line, keeping metadata separate from [DONE]."""
    if isinstance(line, bytes):
        line = line.decode("utf-8")
    tag, _, data = line.strip().partition(":")
    data = data.strip()
    if tag == "event" and data == "error":
        raise ValueError("completion stream sent an SSE error event")
    if tag != "data" or not data:
        return None, False
    if data == "[DONE]":
        return None, True
    payload = json.loads(data)
    if not isinstance(payload, dict):
        raise ValueError("SSE data must be a JSON object")
    error = payload.get("error")
    if error is not None or payload.get("type") == "error":
        message = error.get("message", error) if isinstance(error, dict) else error or payload.get("message")
        raise ValueError(f"completion stream error: {message}")
    return payload, False


def _logprob(value: Any) -> float | None:
    if type(value) in (int, float) and math.isfinite(value) and value <= 0:
        return float(value)
    return None


def collect_top_tokens(logprobs: Any, samples: list[dict[str, Any]], limit: int) -> None:
    if limit <= len(samples) or not isinstance(logprobs, dict):
        return
    for token in logprobs.get("content") or []:
        if len(samples) >= limit or not isinstance(token, dict):
            break
        alternatives = []
        for candidate in token.get("top_logprobs") or []:
            if not isinstance(candidate, dict):
                continue
            logprob = _logprob(candidate.get("logprob"))
            alternatives.append({
                "token": candidate.get("token", ""),
                "logprob": logprob,
                "probability": math.exp(logprob) if logprob is not None else None,
            })
        samples.append({
            "position": len(samples),
            "selected_token": token.get("token", ""),
            "selected_logprob": _logprob(token.get("logprob")),
            "top_tokens": alternatives,
        })


def read_completion(
    lines: Iterable[str | bytes], started: float, top_token_positions: int = 0
) -> dict[str, Any]:
    """Measure through [DONE], excluding response cleanup and closing the socket."""
    first_token_at = first_content_at = last_token_at = None
    output_events = 0
    seen_choice = False
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    usage: dict[str, Any] = {}
    finish_reason = request_id = None
    top_samples: list[dict[str, Any]] = []
    for line in lines:
        chunk, done = parse_sse_line(line)
        if done:
            ended = time.perf_counter()
            break
        if chunk is None:
            continue
        if request_id is None and isinstance(chunk.get("id"), str):
            request_id = chunk["id"]
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        choices = chunk.get("choices") or []
        if not choices:
            continue
        if not isinstance(choices, list) or not isinstance(choices[0], dict):
            raise ValueError("invalid choices in completion stream")
        seen_choice = True
        choice = choices[0]
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict):
            raise ValueError("invalid delta in completion stream")
        text = delta.get("content") or ""
        reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
        if not isinstance(text, str) or not isinstance(reasoning, str):
            raise ValueError("non-text output in completion stream")
        if text or reasoning:
            last_token_at = time.perf_counter()
            output_events += 1
            if first_token_at is None:
                first_token_at = last_token_at
            if text and first_content_at is None:
                first_content_at = last_token_at
        if text:
            content_parts.append(text)
        if reasoning:
            reasoning_parts.append(reasoning)
        if choice.get("finish_reason") is not None:
            finish_reason = choice["finish_reason"]
            if finish_reason in ("error", "abort", "aborted", "failed"):
                raise ValueError(f"completion failed with finish_reason={finish_reason}")
        collect_top_tokens(choice.get("logprobs"), top_samples, top_token_positions)
    else:
        raise RuntimeError("completion stream ended before [DONE]")

    if not seen_choice:
        raise ValueError("completion stream contained no choices")
    latency = ended - started
    ttft = None if first_token_at is None else first_token_at - started
    ttfc = None if first_content_at is None else first_content_at - started
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        if usage.get(key) is not None and (type(usage[key]) is not int or usage[key] < 0):
            raise ValueError(f"invalid {key} in completion usage")
    usage_available = all(usage.get(key) is not None for key in ("prompt_tokens", "completion_tokens"))
    prompt_tokens = usage.get("prompt_tokens") or 0
    completion_tokens = usage.get("completion_tokens") or 0
    total_tokens = usage.get("total_tokens") or prompt_tokens + completion_tokens
    tpot = (
        (last_token_at - first_token_at) / (completion_tokens - 1)
        if usage_available and completion_tokens > 1 and output_events > 1
        and first_token_at is not None and last_token_at is not None
        else None
    )
    decode_seconds = latency - ttft if ttft is not None and latency > ttft else None
    decode_tps = (
        (completion_tokens - 1) / decode_seconds
        if completion_tokens > 1 and decode_seconds is not None else None
    )
    answer = "".join(content_parts)
    reasoning_answer = "".join(reasoning_parts)
    preview = answer or reasoning_answer
    return {
        "ok": True,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "usage_available": usage_available,
        "usage": usage or None,
        "content_events": len(content_parts),
        "ttft_seconds": ttft,
        "ttfc_seconds": ttfc,
        "tpot_seconds": tpot,
        "latency_seconds": latency,
        "decode_seconds": decode_seconds,
        "decode_tokens_per_second": decode_tps,
        "prefill_tokens_per_second_proxy": prompt_tokens / ttft if prompt_tokens and ttft else None,
        "request_output_tokens_per_second": completion_tokens / latency if latency > 0 else 0.0,
        "request_id": request_id,
        "finish_reason": finish_reason,
        "content_text": answer,
        "reasoning_text": reasoning_answer,
        "response_text": preview,
        "response_preview": preview[:200],
        "top_token_samples": top_samples,
        "error": None,
    }


def stream_completion(
    base_url: str,
    model: str,
    content: str | None,
    api_key: str | None,
    timeout: float,
    output_tokens: int,
    temperature: float,
    top_logprobs: int = 0,
    top_token_positions: int = 0,
    enable_thinking: bool | None = None,
    ignore_eos: bool = False,
    messages: list[dict[str, str]] | None = None,
    cache_salt: str | None = None,
    top_p: float | None = None,
    seed: int | None = None,
    include_usage: bool = True,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages if messages is not None else [{"role": "user", "content": content or ""}],
        "max_tokens": output_tokens,
        "temperature": temperature,
        "stream": True,
    }
    if include_usage:
        payload["stream_options"] = {"include_usage": True}
    if enable_thinking is not None:
        payload["chat_template_kwargs"] = {"enable_thinking": enable_thinking}
    if top_logprobs:
        payload.update(logprobs=True, top_logprobs=top_logprobs)
    if ignore_eos:
        payload["ignore_eos"] = True
    if cache_salt:
        payload["cache_salt"] = cache_salt
    if top_p is not None:
        payload["top_p"] = top_p
    if seed is not None:
        payload["seed"] = seed

    started = time.perf_counter()
    try:
        with request_server(base_url, "/v1/chat/completions", api_key, timeout, payload) as response:
            return read_completion(response, started, top_token_positions)
    except http.client.HTTPException as exc:
        raise RuntimeError(f"invalid HTTP stream: {exc}") from exc
