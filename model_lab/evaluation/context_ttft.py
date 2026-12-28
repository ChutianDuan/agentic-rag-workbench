"""Measure synthetic RAG context recall and first output/content latency."""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import sys
import time
from pathlib import Path
from typing import Any

from .client import ServerError, model_ids, redact, request_server, stream_completion
from .common import (
    add_server_options, check_output_paths, parse_int_list, parse_server_args, positive_int,
    run_path, summarize, write_report,
)
from .vllm_report import markdown_number, markdown_table


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    add_server_options(parser, timeout=180)
    parser.add_argument(
        "--context-repeats", type=parse_int_list, default=[100, 400, 800, 1200],
        help="comma-separated numbers of synthetic knowledge chunks, not token counts",
    )
    parser.add_argument("--stream-repeat", type=positive_int, default=3)
    parser.add_argument("--max-tokens", type=positive_int, default=128)
    parser.add_argument("--top-p", type=float, default=1.0)
    parser.add_argument("--output", type=Path, help="default: runs/evaluation/<run>/context_ttft.json")
    parser.add_argument("--ignore-health-fail", action="store_true")
    return parser


def build_context_prompt(repeat: int) -> tuple[str, str]:
    """
    Build a synthetic RAG-like context and insert a needle value.
    The test asks the model to return the exact needle value.
    This tests whether the model can still use the long context.
    """
    needle = f"NEEDLE_VALUE_{repeat}_RAG_CONTEXT_TEST"

    head = (
        "下面是模拟 RAG 检索得到的长上下文。"
        "你需要忽略无关内容，只找出隐藏字段 needle_value。\n\n"
    )

    filler_line = (
        "这是一段模拟知识库片段，描述 vLLM、RAG、向量检索、上下文拼接、"
        "SSE 流式输出、首 token 延迟和服务吞吐量。该片段主要用于构造长上下文。\n"
    )

    lines = []
    insert_pos = repeat // 2

    for i in range(repeat):
        if i == insert_pos:
            lines.append(f"[重要字段] needle_value = {needle}\n")
        else:
            lines.append(f"[chunk-{i:05d}] {filler_line}")

    question = (
        "\n\n问题：请只输出 needle_value 的值，不要解释，不要添加其它内容。"
    )

    prompt = head + "".join(lines) + question
    return prompt, needle


def service_check(args: argparse.Namespace, path: str) -> dict[str, Any]:
    started = time.perf_counter()
    result: dict[str, Any] = {"ok": False, "url": args.base_url + path, "status_code": -1}
    if path == "/v1/models":
        result["model_ids"] = []
    try:
        with request_server(args.base_url, path, args.api_key, args.timeout) as response:
            result["status_code"] = response.status
            body = redact(response.read().decode("utf-8"), args.api_key)
        if path == "/v1/models":
            result["model_ids"] = model_ids(json.loads(body))
        else:
            result["text"] = body[:1000]
        result["ok"] = result["status_code"] == 200
    except (ValueError, RuntimeError, OSError, http.client.HTTPException) as exc:
        if isinstance(exc, ServerError):
            result["status_code"] = exc.status
        result["error"] = redact(str(exc), args.api_key)
    result["elapsed"] = time.perf_counter() - started
    return result


def stream_chat_once(
    args: argparse.Namespace, model: str, prompt: str, expected_needle: str
) -> dict[str, Any]:
    messages = [
        {"role": "system", "content": "你是一个严谨、简洁的中文技术助手。请严格根据用户提供的上下文回答。"},
        {"role": "user", "content": prompt},
    ]
    # Retry only if the provider explicitly rejects the optional field.
    for include_usage in (True, False):
        started = time.perf_counter()
        try:
            result = stream_completion(
                base_url=args.base_url, model=model, api_key=args.api_key, timeout=args.timeout,
                content=None, messages=messages, temperature=args.temperature, top_p=args.top_p,
                output_tokens=args.max_tokens, include_usage=include_usage,
            )
            output = result["content_text"]
            elapsed = result["latency_seconds"]
            return {
                "ok": True,
                "status_code": 200,
                "error": None,
                "ttft_seconds": result["ttft_seconds"],
                "ttfc_seconds": result["ttfc_seconds"],
                "latency_seconds": elapsed,
                "output_preview": output[:500],
                "output_chars": len(output),
                "chunks": result["content_events"],
                "chars_per_second": len(output) / elapsed if elapsed > 0 else None,
                "needle_hit": expected_needle in output,
                "needle_exact": output.strip() == expected_needle,
                "usage": result["usage"],
                "include_usage": include_usage,
            }
        except (ValueError, RuntimeError, OSError) as exc:
            status = exc.status if isinstance(exc, ServerError) else -1
            if include_usage and status in (400, 422) and "stream_options" in str(exc):
                continue
            return {
                "ok": False,
                "status_code": status,
                "error": redact(str(exc), args.api_key),
                "ttft_seconds": None,
                "ttfc_seconds": None,
                "latency_seconds": time.perf_counter() - started,
                "output_preview": "",
                "output_chars": 0,
                "chunks": 0,
                "chars_per_second": None,
                "needle_hit": False,
                "needle_exact": False,
                "usage": None,
                "include_usage": include_usage,
            }
    raise AssertionError("missing stream result")


def summarize_runs(results: list[dict[str, Any]]) -> dict[str, Any]:
    successful = [r for r in results if r["ok"]]
    hits = sum(r["needle_hit"] for r in successful)
    exact = sum(r["needle_exact"] for r in successful)

    def metric(key: str) -> dict[str, float | int | None]:
        return summarize(r[key] for r in successful if r[key] is not None)

    return {
        "context_repeat": results[0]["context_repeat"],
        "prompt_chars": results[0]["prompt_chars"],
        "runs": len(results),
        "success": len(successful),
        "success_rate": len(successful) / len(results),
        "needle_hits": hits,
        "needle_hit_rate": hits / len(successful) if successful else None,
        "needle_exact": exact,
        "needle_exact_rate": exact / len(successful) if successful else None,
        "ttft_seconds": metric("ttft_seconds"),
        "ttfc_seconds": metric("ttfc_seconds"),
        "latency_seconds": metric("latency_seconds"),
        "chars_per_second": metric("chars_per_second"),
    }


def run_context_ttft_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    report: dict[str, Any] = {
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "config": {
            "base_url": args.base_url,
            "api_key_configured": bool(args.api_key),
            "model": args.model,
            "context_repeats": args.context_repeats,
            "stream_repeat": args.stream_repeat,
            "max_tokens": args.max_tokens,
            "temperature": args.temperature,
            "top_p": args.top_p,
            "timeout": args.timeout,
        },
        "health": service_check(args, "/health"),
        "models": None,
        "tests": [],
        "summary": [],
    }
    if not report["health"]["ok"] and not args.ignore_health_fail:
        print("Health check failed. See report or pass --ignore-health-fail.", file=sys.stderr)
        return report
    report["models"] = service_check(args, "/v1/models")
    ids = report["models"]["model_ids"]
    model = args.model or next(iter(ids), None)
    if not model:
        print("No model discovered. Specify --model.", file=sys.stderr)
        return report
    if model not in ids:
        print("Warning: requested model was not listed by /v1/models", file=sys.stderr)
    report["config"]["model"] = model
    for repeat in args.context_repeats:
        prompt, needle = build_context_prompt(repeat)
        results = []
        for run_index in range(1, args.stream_repeat + 1):
            result = stream_chat_once(args, model, prompt, needle)
            result.update(
                context_repeat=repeat,
                prompt_chars=len(prompt),
                expected_needle=needle,
                run_index=run_index,
            )
            results.append(result)
        report["tests"].extend(results)
        summary = summarize_runs(results)
        report["summary"].append(summary)
        print(
            f"chunks={repeat} success={summary['success']}/{summary['runs']} "
            f"needle_hits={summary['needle_hits']} exact={summary['needle_exact']} "
            f"median TTFC (s)={markdown_number(summary['ttfc_seconds']['p50'], 3)}"
        )
    return report


def render_markdown(report: dict[str, Any]) -> str:
    config = report["config"]
    checks = [report["health"], report.get("models") or {}]
    lines = [
        "# 长上下文检索与流式延迟",
        "",
        f"生成时间（UTC） `{report['created_at']}`",
        "",
        f"模型 `{config['model']}`，服务 `{config['base_url']}`，"
        f"max_tokens={config['max_tokens']}，temperature={config['temperature']}，"
        f"top_p={config['top_p']}，每档 {config['stream_repeat']} 次。",
        "",
        "## 服务检查",
        "",
        markdown_table(
            ["接口", "状态码", "结果"],
            [[check.get("url", "-"), check.get("status_code", "-"),
              check.get("error") or check.get("model_ids") or check.get("text") or "-"]
             for check in checks],
        ),
        "",
        "## 汇总",
        "",
        "TTFT 计到首个非空推理或正文片段，TTFC 只计到首个正文片段。"
        "命中要求正文包含目标值，精确匹配要求去掉两端空白后只剩该值。两者均以成功请求为分母。",
        "",
        markdown_table(
            ["片段", "字符", "成功/总数", "命中", "精确匹配", "TTFT P50 (s)", "TTFC 平均 (s)",
             "TTFC P50 (s)", "TTFC P95 (s)", "E2E 平均 (s)", "字符/s"],
            [[s["context_repeat"], s["prompt_chars"], f"{s['success']}/{s['runs']}",
              s["needle_hits"], s["needle_exact"], markdown_number(s["ttft_seconds"]["p50"], 3),
              markdown_number(s["ttfc_seconds"]["mean"], 3), markdown_number(s["ttfc_seconds"]["p50"], 3),
              markdown_number(s["ttfc_seconds"]["p95"], 3), markdown_number(s["latency_seconds"]["mean"], 3),
              markdown_number(s["chars_per_second"]["mean"], 3)]
             for s in report["summary"]],
        ),
        "",
        "## 逐次结果",
        "",
        markdown_table(
            ["片段", "轮次", "状态", "TTFT (s)", "TTFC (s)", "E2E (s)", "字符", "命中", "输出或失败原因"],
            [[r["context_repeat"], r["run_index"], "OK" if r["ok"] else "FAIL",
              markdown_number(r["ttft_seconds"], 3), markdown_number(r["ttfc_seconds"], 3),
              markdown_number(r["latency_seconds"], 3), r["output_chars"], "是" if r["needle_hit"] else "否",
              (r["error"] or r["output_preview"])[:120]] for r in report["tests"]],
        ),
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parse_server_args(parser, argv)
    if not 0 < args.top_p <= 1:
        parser.error("--top-p must be in (0, 1]")
    path = args.output or run_path("evaluation", "context_ttft.json")
    try:
        check_output_paths(path, path.with_suffix(".md"))
        report = run_context_ttft_benchmark(args)
        write_report(report, path, path.with_suffix(".md"), render_markdown(report))
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {redact(str(exc), args.api_key)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    print(f"JSON report: {path}\nMarkdown report: {path.with_suffix('.md')}")
    if not report["tests"]:
        return 2
    return 1 if any(not result["ok"] for result in report["tests"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
