"""Calibrated prompt sweeps and the fixed vLLM performance matrix."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import platform
import secrets
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .client import http_json, probe_server, redact, stream_completion
from .common import (
    add_server_options,
    check_output_paths,
    parse_int_list,
    parse_server_args,
    positive_float,
    positive_int,
    run_path,
    summarize,
    write_report,
)
from .monitoring import CaseMonitor, gpu_inventory
from .vllm_report import markdown_number, render_markdown_report


def parse_gpu_list(value: str) -> list[int]:
    try:
        numbers = [int(item.strip()) for item in value.split(",")]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected comma-separated GPU indices") from exc
    if not numbers or any(number < 0 for number in numbers):
        raise argparse.ArgumentTypeError("GPU indices must be non-negative integers")
    return numbers


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Test prompt context, concurrency, latency, token throughput, and "
            "top-token log probabilities on an OpenAI-compatible vLLM server."
        )
    )
    add_server_options(parser)
    parser.add_argument(
        "--context-lengths",
        type=parse_int_list,
        default=[512, 2048],
        metavar="TOKENS",
        help="comma-separated target prompt-token counts (default: 512,2048)",
    )
    parser.add_argument(
        "--concurrencies",
        type=parse_int_list,
        default=[1, 2],
        metavar="N",
        help="comma-separated concurrent request counts (default: 1,2)",
    )
    parser.add_argument("--output-tokens", type=positive_int, default=64)
    parser.add_argument(
        "--requests-per-case",
        type=int,
        default=0,
        help="requests per context/concurrency case; 0 means one per worker",
    )
    parser.add_argument(
        "--top-logprobs",
        type=int,
        default=5,
        help="candidate tokens saved at each sampled output position (0-20)",
    )
    parser.add_argument(
        "--top-token-positions",
        type=int,
        default=3,
        help="number of generated positions whose top tokens are printed",
    )
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument(
        "--enable-thinking",
        action="store_true",
        help="enable Qwen thinking output (disabled by default for stable measurement)",
    )
    parser.add_argument(
        "--ignore-eos",
        action="store_true",
        help="force generation toward --output-tokens; useful for throughput tests",
    )
    parser.add_argument("--output", type=Path, help="JSON path (default: runs/evaluation/<run>/vllm.json)")
    parser.add_argument(
        "--full-report",
        action="store_true",
        help=(
            "run the fixed TTFT, generation, concurrency, maximum-context, and "
            "multi-turn benchmark suites and write JSON plus Markdown reports"
        ),
    )
    parser.add_argument(
        "--markdown-output",
        type=Path,
        help="Markdown report path; full-report mode derives it from --output if omitted",
    )
    parser.add_argument(
        "--gpu-indices",
        type=parse_gpu_list,
        default=[],
        metavar="INDICES",
        help="physical GPU indices to sample locally with nvidia-smi (default: disabled)",
    )
    parser.add_argument(
        "--monitor-interval",
        type=positive_float,
        default=0.2,
        help="GPU and /metrics sampling interval in seconds (default: 0.2)",
    )
    parser.add_argument(
        "--startup-failure",
        action="append",
        default=[],
        metavar="TEXT",
        help="record a failed server-start attempt in the full report",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="allow replacing an existing --output report",
    )
    return parser


def token_count(
    base_url: str,
    model: str,
    content: str,
    api_key: str | None,
    timeout: float,
    enable_thinking: bool,
    messages: list[dict[str, str]] | None = None,
) -> tuple[int, int | None]:
    response = http_json(
        base_url,
        "/tokenize",
        api_key,
        timeout,
        {
            "model": model,
            "messages": (
                messages if messages is not None else [{"role": "user", "content": content}]
            ),
            "chat_template_kwargs": {"enable_thinking": enable_thinking},
        },
    )
    if not isinstance(response, dict):
        raise ValueError("/tokenize response must be an object")
    count = response.get("count")
    if count is None and isinstance(response.get("tokens"), list):
        count = len(response["tokens"])
    if type(count) is not int or count < 0:
        raise ValueError("/tokenize response has no valid token count")
    limit = response.get("max_model_len")
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ValueError("/tokenize returned an invalid max_model_len")
    return count, limit


def make_prompt(repetitions: int) -> str:
    unit = (
        "A benchmark measures request latency and token throughput under a fixed "
        "workload. Keep reading this neutral filler sentence. "
    )
    return (
        "This is a context-length benchmark. Read the text, then follow the final "
        "instruction.\n\n"
        + unit * repetitions
        + "\n\nFinal instruction: explain in detail how context length and concurrency "
        "affect latency and throughput in an inference server."
    )


def calibrate_prompt(
    target: int,
    base_url: str,
    model: str,
    api_key: str | None,
    timeout: float,
    enable_thinking: bool,
    measurements: dict[int, tuple[int, int | None]] | None = None,
) -> tuple[str, int, int | None]:
    cache = measurements if measurements is not None else {}

    def measure(repetitions: int) -> tuple[int, int | None]:
        if repetitions not in cache:
            cache[repetitions] = token_count(
                base_url,
                model,
                make_prompt(repetitions),
                api_key,
                timeout,
                enable_thinking,
            )
        return cache[repetitions]

    base_count, max_model_len = measure(0)
    if max_model_len and target > int(max_model_len):
        raise ValueError(f"target {target} exceeds server max_model_len {max_model_len}")
    if target <= base_count:
        return make_prompt(0), base_count, max_model_len

    low, high = 0, 1
    while measure(high)[0] < target:
        if measure(high)[0] <= measure(low)[0]:
            raise RuntimeError("/tokenize token count did not increase with the prompt")
        low, high = high, high * 2
        if high > 1_000_000:
            raise RuntimeError(f"could not construct a {target}-token prompt")

    while low + 1 < high:
        middle = (low + high) // 2
        if measure(middle)[0] < target:
            low = middle
        else:
            high = middle

    candidates = (low, high)
    best = min(candidates, key=lambda value: abs(measure(value)[0] - target))
    actual, max_model_len = measure(best)
    return make_prompt(best), actual, max_model_len


def prepare_prompts(
    targets: list[int], args: argparse.Namespace, model: str
) -> tuple[dict[int, tuple[str, int]], int | None]:
    """Reuse token counts only within one server, model and thinking configuration."""
    prompts: dict[int, tuple[str, int]] = {}
    measurements: dict[int, tuple[int, int | None]] = {}
    limit = None
    print("Calibrating prompts with /tokenize ...")
    for target in targets:
        if args.full_report and limit and target > limit:
            continue
        prompt, actual, reported_max = calibrate_prompt(
            target, args.base_url, model, args.api_key, args.timeout,
            args.enable_thinking and not args.full_report, measurements,
        )
        if reported_max is not None:
            limit = int(reported_max)
        if not args.full_report and limit and actual + args.output_tokens > limit:
            raise ValueError(
                f"context {actual} + output {args.output_tokens} exceeds server max_model_len {limit}"
            )
        prompts[target] = (prompt, actual)
        print(f"  target={target}, calibrated={actual}")
    return prompts, limit


def one_request(
    request_index: int,
    prompt_target: int,
    prompt_actual: int,
    request_kwargs: dict[str, Any],
) -> dict[str, Any]:
    started = time.perf_counter()
    request_kwargs = dict(request_kwargs)
    request_kwargs.setdefault("cache_salt", secrets.token_urlsafe(32))
    requested_output_tokens = int(request_kwargs["output_tokens"])
    fixed_output = bool(request_kwargs.get("ignore_eos"))
    try:
        result = stream_completion(**request_kwargs)
    except Exception as exc:
        result = {
            "ok": False,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "usage_available": False,
            "ttft_seconds": None,
            "ttfc_seconds": None,
            "tpot_seconds": None,
            "latency_seconds": time.perf_counter() - started,
            "decode_seconds": None,
            "decode_tokens_per_second": 0.0,
            "prefill_tokens_per_second_proxy": 0.0,
            "request_output_tokens_per_second": 0.0,
            "request_id": None,
            "finish_reason": None,
            "content_text": "",
            "reasoning_text": "",
            "response_text": "",
            "response_preview": "",
            "top_token_samples": [],
            "error": redact(str(exc), request_kwargs.get("api_key")),
        }
    result.update(
        {
            "request_index": request_index,
            "target_prompt_tokens": prompt_target,
            "calibrated_prompt_tokens": prompt_actual,
            "requested_output_tokens": requested_output_tokens,
            "output_token_target_met": (
                result.get("usage_available", True)
                and int(result["completion_tokens"]) == requested_output_tokens
                if result["ok"] and fixed_output
                else None
            ),
        }
    )
    return result


def summarize_timings(
    results: list[dict[str, Any]], key: str
) -> dict[str, float | int | None]:
    metrics = summarize(
        float(value)
        for item in results
        if item["ok"] and (value := item.get(key)) is not None
    )
    metrics.pop("min")
    return metrics


def summarize_case(
    target: int,
    actual: int,
    concurrency: int,
    wall_seconds: float,
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    successful = [item for item in results if item["ok"]]

    def speed(key: str) -> dict[str, float | int | None]:
        metrics = summarize_timings(successful, key)
        return {stat: metrics[stat] for stat in ("mean", "p50", "p95")}

    prompt_tokens = sum(int(item["prompt_tokens"]) for item in successful)
    completion_tokens = sum(int(item["completion_tokens"]) for item in successful)
    total_tokens = sum(int(item["total_tokens"]) for item in successful)

    def rate(total: int) -> float:
        return total / wall_seconds if wall_seconds > 0 else 0.0

    return {
        "target_prompt_tokens": target,
        "calibrated_prompt_tokens": actual,
        "concurrency": concurrency,
        "request_count": len(results),
        "success_count": len(successful),
        "error_count": len(results) - len(successful),
        "usage_available_count": sum(
            item.get("usage_available") is True for item in successful
        ),
        "input_calibration_match_count": sum(
            item.get("usage_available") is True and item["prompt_tokens"] == actual
            for item in successful
        ),
        "output_target_met_count": sum(
            item.get("output_token_target_met") is True for item in successful
        ),
        "wall_seconds": wall_seconds,
        "requests_per_second": rate(len(successful)),
        "input_tokens_per_second": rate(prompt_tokens),
        "output_tokens_per_second": rate(completion_tokens),
        "total_tokens_per_second": rate(total_tokens),
        "mean_request_output_tokens_per_second": (
            statistics.fmean(
                float(item["request_output_tokens_per_second"]) for item in successful
            )
            if successful
            else 0.0
        ),
        "client_decode_tokens_per_second": speed("decode_tokens_per_second"),
        "client_prefill_tokens_per_second_proxy": speed("prefill_tokens_per_second_proxy"),
        **{
            key: summarize_timings(results, key)
            for key in ("latency_seconds", "ttft_seconds", "ttfc_seconds", "tpot_seconds")
        },
        "requests": results,
    }


def print_case(summary: dict[str, Any]) -> None:
    latency = summary["latency_seconds"]
    ttft = summary["ttft_seconds"]
    print(
        f"{summary['target_prompt_tokens']:>6}/{summary['calibrated_prompt_tokens']:<6} "
        f"{summary['concurrency']:>4} "
        f"{summary['success_count']:>2}/{summary['request_count']:<2} "
        f"{summary['wall_seconds']:>7.2f} "
        f"{summary['requests_per_second']:>7.2f} "
        f"{summary['input_tokens_per_second']:>10.1f} "
        f"{summary['output_tokens_per_second']:>11.1f} "
        f"{summary['total_tokens_per_second']:>10.1f} "
        f"{markdown_number(ttft['p50']):>8} "
        f"{markdown_number(ttft['p95']):>8} "
        f"{markdown_number(latency['p50']):>8} "
        f"{markdown_number(latency['p95']):>8} "
        f"{markdown_number(summary['ttfc_seconds']['p50']):>8} "
        f"{markdown_number(summary['tpot_seconds']['p50'], scale=1000):>8}"
    )


def print_top_tokens(cases: list[dict[str, Any]]) -> None:
    print("\nTop-token samples (first successful request per case):")
    found = False
    for case in cases:
        request = next((item for item in case["requests"] if item["ok"]), None)
        if not request or not request["top_token_samples"]:
            continue
        found = True
        print(
            f"  context={case['target_prompt_tokens']} concurrency={case['concurrency']}"
        )
        for sample in request["top_token_samples"]:
            candidates = ", ".join(
                f"{json.dumps(item['token'], ensure_ascii=False)}="
                f"{markdown_number(item['probability'], 4)}"
                for item in sample["top_tokens"]
            )
            print(
                f"    position {sample['position']}: selected="
                f"{json.dumps(sample['selected_token'], ensure_ascii=False)}; {candidates}"
            )
    if not found:
        print("  No logprob samples returned. Set --top-logprobs above 0 and check server support.")


def run_case_requests(
    target: int,
    actual: int,
    concurrency: int,
    request_count: int,
    request_kwargs: dict[str, Any],
) -> dict[str, Any]:
    started = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [
            executor.submit(one_request, index, target, actual, request_kwargs)
            for index in range(request_count)
        ]
        results = [future.result() for future in futures]
    return summarize_case(target, actual, concurrency, time.perf_counter() - started, results)


def run_monitored_case(
    case_id: str,
    target: int,
    actual: int,
    concurrency: int,
    request_count: int,
    request_kwargs: dict[str, Any],
    args: argparse.Namespace,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    monitor = CaseMonitor(
        case_id,
        args.base_url,
        args.api_key,
        args.gpu_indices,
        args.monitor_interval,
    )
    monitor.start()
    try:
        summary = run_case_requests(target, actual, concurrency, request_count, request_kwargs)
    finally:
        monitoring = monitor.stop()
    summary.update(
        {
            "case_id": case_id,
            "requested_output_tokens": int(request_kwargs["output_tokens"]),
            "monitoring": {
                key: value
                for key, value in monitoring.items()
                if key not in {"gpu_samples", "vllm_samples"}
            },
        }
    )
    return summary, monitoring["gpu_samples"], monitoring["vllm_samples"]


def make_common_request(
    args: argparse.Namespace,
    model: str,
    content: str | None,
    output_tokens: int,
) -> dict[str, Any]:
    fixed = args.full_report
    return {
        "base_url": args.base_url,
        "model": model,
        "content": content,
        "api_key": args.api_key,
        "timeout": args.timeout,
        "output_tokens": output_tokens,
        "temperature": 0.0 if fixed else args.temperature,
        "top_logprobs": 0 if fixed else args.top_logprobs,
        "top_token_positions": 0 if fixed else args.top_token_positions,
        "enable_thinking": False if fixed else args.enable_thinking,
        "ignore_eos": fixed or args.ignore_eos,
    }


def run_multi_turn_suite(
    args: argparse.Namespace,
    model: str,
    turn_prompt: str,
    turn_count: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    messages: list[dict[str, str]] = [
        {
            "role": "system",
            "content": (
                "You are participating in a deterministic multi-turn inference "
                "benchmark. Answer each request directly and consistently."
            ),
        }
    ]
    session_salt = secrets.token_urlsafe(32)
    turns: list[dict[str, Any]] = []
    all_gpu_samples: list[dict[str, Any]] = []
    all_vllm_samples: list[dict[str, Any]] = []

    for turn_number in range(1, turn_count + 1):
        messages.append(
            {
                "role": "user",
                "content": f"Conversation turn {turn_number}.\n\n{turn_prompt}",
            }
        )
        case_id = f"multi_turn_{turn_number}"
        actual, model_limit = token_count(
            args.base_url, model, "", args.api_key, args.timeout, False, messages
        )
        if model_limit and actual + 128 > int(model_limit):
            turns.append(
                {
                    "turn": turn_number,
                    "case_id": case_id,
                    "request_count": 0,
                    "success_count": 0,
                    "error_count": 0,
                    "prompt_tokens": actual,
                    "completion_tokens": 0,
                    "ttft_seconds": None,
                    "ttfc_seconds": None,
                    "tpot_seconds": None,
                    "latency_seconds": None,
                    "decode_tokens_per_second": None,
                    "output_token_target_met": None,
                    "error": f"calibrated prompt {actual} + output 128 exceeds {model_limit}",
                    "monitoring": {},
                }
            )
            break
        request_kwargs = make_common_request(args, model, None, 128)
        request_kwargs.update(messages=list(messages), cache_salt=session_salt)
        case, gpu_samples, vllm_samples = run_monitored_case(
            case_id,
            actual,
            actual,
            1,
            1,
            request_kwargs,
            args,
        )
        result = case["requests"][0]
        turn = {
            "turn": turn_number,
            "case_id": case_id,
            **{key: case[key] for key in ("request_count", "success_count", "error_count", "monitoring")},
            **{key: result[key] for key in (
                "prompt_tokens", "completion_tokens", "ttft_seconds", "ttfc_seconds",
                "tpot_seconds", "latency_seconds", "decode_seconds", "decode_tokens_per_second",
                "output_token_target_met", "response_preview", "error",
            )},
            "request": result,
        }
        turns.append(turn)
        all_gpu_samples.extend(gpu_samples)
        all_vllm_samples.extend(vllm_samples)
        if not result["ok"]:
            break
        messages.append(
            {
                "role": "assistant",
                "content": result["response_text"],
            }
        )
    return turns, all_gpu_samples, all_vllm_samples


def run_full_benchmark(
    args: argparse.Namespace,
    model: str,
    available_models: list[str],
    version: Any,
) -> dict[str, Any]:
    settings: dict[str, Any] = {
        "monitor_interval_seconds": args.monitor_interval,
        "monitor_gpu_indices": args.gpu_indices,
        "ttft_prompt_tokens": [100, 1024, 4096, 8192, 16384, 32768],
        "ttft_requests_per_length": 10,
        "generation_cases": [[100, 128], [1024, 512], [8192, 1024]],
        "generation_requests_per_case": 3,
        "concurrency_levels": [1, 2, 4, 8],
        "concurrency_requests_per_case": 20,
        "max_context_prompt_tokens": [32768, 49152, 65536],
        "max_context_requests_per_length": 3,
        "multi_turn_count": 10,
    }
    prompt_targets = sorted({
        100, 128, 1024, *settings["ttft_prompt_tokens"], *settings["max_context_prompt_tokens"],
        *(pair[0] for pair in settings["generation_cases"]),
    })
    prompts, server_max_model_len = prepare_prompts(prompt_targets, args, model)
    if server_max_model_len and prompts[100][1] + 8 > server_max_model_len:
        raise ValueError("the warmup request exceeds server max_model_len")
    warmup_kwargs = make_common_request(args, model, prompts[100][0], 8)
    print("Running one 100 -> 8 warmup request ...")
    warmup = one_request(0, 100, prompts[100][1], warmup_kwargs)
    if not warmup["ok"]:
        raise RuntimeError(f"full-report warmup failed: {warmup['error']}")

    suites: dict[str, Any] = {
        "ttft": [],
        "generation": [],
        "concurrency": [],
        "max_context": [],
        "multi_turn": [],
    }
    all_gpu_samples: list[dict[str, Any]] = []
    all_vllm_samples: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = [
        {"stage": "server_start", "error": redact(item, args.api_key)}
        for item in args.startup_failure
    ]

    def record_case(suite: str, case: dict[str, Any]) -> None:
        suites[suite].append(case)
        for request in case["requests"]:
            if not request["ok"]:
                failures.append(
                    {
                        "stage": suite,
                        "case_id": case["case_id"],
                        "request_index": request["request_index"],
                        "error": request["error"],
                    }
                )
        expected = case["request_count"]
        if case["output_target_met_count"] != expected:
            failures.append(
                {
                    "stage": suite,
                    "case_id": case["case_id"],
                    "error": (
                        "fixed output target reached by "
                        f"{case['output_target_met_count']}/{expected} requests"
                    ),
                }
            )

    def run_case(
        suite: str, case_id: str, target: int, output: int, concurrency: int, count: int
    ) -> dict[str, Any] | None:
        actual = prompts[target][1] if target in prompts else target
        if server_max_model_len and actual + output > server_max_model_len:
            message = (
                f"prompt {actual} + output {output} exceeds "
                f"server max_model_len {server_max_model_len}"
            )
            failures.append({"stage": suite, "case_id": case_id, "error": message})
            print(f"  {case_id}: {message}", file=sys.stderr)
            return None
        request_kwargs = make_common_request(args, model, prompts[target][0], output)
        case, gpu_samples, vllm_samples = run_monitored_case(
            case_id, target, actual, concurrency, count, request_kwargs, args
        )
        record_case(suite, case)
        all_gpu_samples.extend(gpu_samples)
        all_vllm_samples.extend(vllm_samples)
        print_case(case)
        return case

    print("\nTTFT suite")
    for target in settings["ttft_prompt_tokens"]:
        run_case("ttft", f"ttft_{target}", target, 8, 1, settings["ttft_requests_per_length"])

    print("\nGeneration suite")
    for input_tokens, output_tokens in settings["generation_cases"]:
        run_case(
            "generation",
            f"generation_{input_tokens}_{output_tokens}",
            input_tokens,
            output_tokens,
            1,
            settings["generation_requests_per_case"],
        )

    print("\nConcurrency suite")
    for concurrency in settings["concurrency_levels"]:
        run_case(
            "concurrency", f"concurrency_{concurrency}", 1024, 256, concurrency,
            settings["concurrency_requests_per_case"],
        )

    print("\nMaximum-context suite")
    validated_max_context = 0
    validated_calibrated_context = 0
    required = settings["max_context_requests_per_length"]
    for target in settings["max_context_prompt_tokens"]:
        case = run_case("max_context", f"max_context_{target}", target, 128, 1, required)
        if case is None:
            break
        matches = case["input_calibration_match_count"]
        if matches != required:
            failures.append({
                "stage": "max_context",
                "case_id": case["case_id"],
                "error": (
                    f"usage.prompt_tokens matched calibration {case['calibrated_prompt_tokens']} "
                    f"for {matches}/{required} requests"
                ),
            })
        case["validated"] = (
            case["success_count"] == required
            and matches == required
            and case["output_target_met_count"] == required
        )
        if not case["validated"]:
            break
        validated_max_context = target
        validated_calibrated_context = case["calibrated_prompt_tokens"]

    print("\nMulti-turn suite")
    if 128 in prompts:
        multi_turn, gpu_samples, vllm_samples = run_multi_turn_suite(
            args, model, prompts[128][0], settings["multi_turn_count"]
        )
        suites["multi_turn"] = multi_turn
        all_gpu_samples.extend(gpu_samples)
        all_vllm_samples.extend(vllm_samples)
    else:
        failures.append({"stage": "multi_turn", "error": "prompt exceeds server max_model_len"})
    for turn in suites["multi_turn"]:
        if turn["error_count"] or turn["output_token_target_met"] is not True:
            failures.append(
                {
                    "stage": "multi_turn",
                    "case_id": turn["case_id"],
                    "error": turn["error"] or "fixed output target was not reached",
                }
            )
        print(
            f"  turn={turn['turn']:>2} prompt={turn['prompt_tokens']:>5} "
            f"completion={turn['completion_tokens']:>3} "
            f"ttft={markdown_number(turn['ttft_seconds'])}s "
            f"e2e={markdown_number(turn['latency_seconds'])}s"
        )

    inventory_error = None
    try:
        inventory = gpu_inventory(args.gpu_indices)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        inventory = []
        inventory_error = str(exc)
    return {
        "created_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "system": {
            "platform": platform.platform(),
            "python_version": platform.python_version(),
            "gpus": inventory,
            "gpu_inventory_error": inventory_error,
        },
        "server": {
            "base_url": args.base_url,
            "vllm_version": version,
            "model": model,
            "available_models": available_models,
            "max_model_len": server_max_model_len,
        },
        "server_profile": {
            "name": None,
            "physical_gpu_indices": None,
            "tensor_parallel_size": None,
            "max_num_seqs": None,
            "gpu_memory_utilization": None,
            "enforce_eager": None,
            "language_model_only": None,
            "reasoning_enabled": False,
            "logprobs_enabled": False,
        },
        "settings": settings,
        "validated_max_context_tokens": validated_max_context,
        "validated_calibrated_context_tokens": validated_calibrated_context,
        "suites": suites,
        "gpu_samples": all_gpu_samples,
        "vllm_metrics": all_vllm_samples,
        "failures": failures,
    }


def prepare_report_paths(args: argparse.Namespace) -> None:
    if args.output is None:
        args.output = run_path("evaluation", "vllm.json")
    if args.full_report and args.markdown_output is None:
        args.markdown_output = args.output.with_suffix(".md")


def write_full_report(
    report: dict[str, Any], json_path: Path, markdown_path: Path, *, overwrite: bool = False
) -> None:
    write_report(
        report, json_path, markdown_path, render_markdown_report(report), overwrite=overwrite
    )


def validate_args(args: argparse.Namespace) -> None:
    if args.requests_per_case < 0:
        raise ValueError("--requests-per-case cannot be negative")
    if not 0 <= args.top_logprobs <= 20:
        raise ValueError("--top-logprobs must be between 0 and 20")
    if args.top_token_positions < 0:
        raise ValueError("--top-token-positions cannot be negative")
    if args.warmup < 0:
        raise ValueError("--warmup cannot be negative")
    if args.markdown_output and not args.full_report:
        raise ValueError("--markdown-output requires --full-report")
    check_output_paths(args.output, args.markdown_output, overwrite=args.overwrite)


def main(argv: list[str] | None = None) -> int:
    args = parse_server_args(build_parser(), argv)
    try:
        prepare_report_paths(args)
        validate_args(args)
        available_models, version = probe_server(args.base_url, args.api_key, args.timeout)
        model = args.model or available_models[0]

        print(f"Server: {args.base_url}")
        print(f"vLLM:   {version or 'unknown'}")
        print(f"Model:  {model}")
        if model not in available_models:
            print("Warning: requested model was not listed by /v1/models", file=sys.stderr)

        if args.full_report:
            report = run_full_benchmark(
                args, model, available_models, version
            )
            assert args.output is not None
            assert args.markdown_output is not None
            write_full_report(report, args.output, args.markdown_output, overwrite=args.overwrite)
            print(f"\nJSON report:     {args.output}")
            print(f"Markdown report: {args.markdown_output}")
            return 1 if report["failures"] else 0

        prompts, server_max_model_len = prepare_prompts(args.context_lengths, args, model)
        common = make_common_request(args, model, None, args.output_tokens)

        if args.warmup:
            target = args.context_lengths[0]
            prompt, actual = prompts[target]
            print(f"Running {args.warmup} warmup request(s) ...")
            warmup_kwargs = dict(common)
            warmup_kwargs.update(
                {
                    "content": prompt,
                    "output_tokens": min(args.output_tokens, 16),
                    "top_logprobs": 0,
                    "top_token_positions": 0,
                }
            )
            for index in range(args.warmup):
                result = one_request(index, target, actual, warmup_kwargs)
                if not result["ok"]:
                    raise RuntimeError(f"warmup failed: {result['error']}")

        print("\nResults")
        print(
            "target/actual  conc  ok/n  wall_s   req/s   input_t/s  output_t/s  "
            "total_t/s  ttft_p50 ttft_p95  lat_p50  lat_p95 ttfc_p50  tpot_ms"
        )
        cases: list[dict[str, Any]] = []
        for target in args.context_lengths:
            prompt, actual = prompts[target]
            for concurrency in args.concurrencies:
                request_count = args.requests_per_case or concurrency
                request_kwargs = dict(common)
                request_kwargs["content"] = prompt
                summary = run_case_requests(
                    target, actual, concurrency, request_count, request_kwargs
                )
                cases.append(summary)
                print_case(summary)
                for failed in (item for item in summary["requests"] if not item["ok"]):
                    print(
                        f"  request {failed['request_index']} failed: {failed['error']}",
                        file=sys.stderr,
                    )

        if args.top_logprobs:
            print_top_tokens(cases)

        report = {
            "created_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "server": {
                "base_url": args.base_url,
                "vllm_version": version,
                "model": model,
                "available_models": available_models,
                "max_model_len": server_max_model_len,
            },
            "settings": {
                "context_lengths": args.context_lengths,
                "concurrencies": args.concurrencies,
                "output_tokens": args.output_tokens,
                "requests_per_case": args.requests_per_case,
                "temperature": args.temperature,
                "top_logprobs": args.top_logprobs,
                "top_token_positions": args.top_token_positions,
                "enable_thinking": args.enable_thinking,
                "ignore_eos": args.ignore_eos,
                "warmup": args.warmup,
            },
            "cases": cases,
        }
        write_report(report, args.output, overwrite=args.overwrite)
        print(f"\nJSON report: {args.output}")
        incomplete = any(
            case["error_count"]
            or (args.ignore_eos and case["output_target_met_count"] != case["request_count"])
            for case in cases
        )
        return 1 if incomplete else 0
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {redact(str(exc), args.api_key)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
