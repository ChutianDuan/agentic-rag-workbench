"""Markdown renderer for the fixed vLLM performance matrix."""

from __future__ import annotations

import statistics
from typing import Any


def markdown_number(value: Any, digits: int = 2, scale: float = 1.0) -> str:
    if value is None:
        return "-"
    return f"{float(value) * scale:.{digits}f}"


def markdown_table(headers_: list[str], rows: list[list[Any]]) -> str:
    def clean(value: Any) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ")

    lines = [
        "| " + " | ".join(clean(item) for item in headers_) + " |",
        "| " + " | ".join("---" for _ in headers_) + " |",
    ]
    lines.extend(
        "| " + " | ".join(clean(item) for item in row) + " |" for row in rows
    )
    return "\n".join(lines)


def case_gauge(case: dict[str, Any], name: str, field: str = "peak") -> float | None:
    gauge = case.get("monitoring", {}).get("vllm_gauges", {}).get(name)
    return gauge.get(field) if isinstance(gauge, dict) else None


def case_server_metric(case: dict[str, Any], name: str) -> float | None:
    value = case.get("monitoring", {}).get(name)
    return float(value) if isinstance(value, (int, float)) else None


def case_gpu_text(case: dict[str, Any], field: str) -> str:
    gpu = case.get("monitoring", {}).get("gpu", {})
    values = [
        f"GPU {index} {markdown_number(stats.get(field), 0)} MiB"
        for index, stats in sorted(gpu.items(), key=lambda item: int(item[0]))
    ]
    return " / ".join(values) if values else "-"


def all_cases(report: dict[str, Any]) -> list[dict[str, Any]]:
    suites = report["suites"]
    cases = [
        case
        for suite in ("ttft", "generation", "concurrency", "max_context")
        for case in suites[suite]
    ]
    cases.extend(suites["multi_turn"])
    return cases


def render_markdown_report(report: dict[str, Any]) -> str:
    suites = report["suites"]
    ttft_cases = suites["ttft"]
    generation_cases = suites["generation"]
    concurrency_cases = suites["concurrency"]
    max_context_cases = suites["max_context"]
    multi_turn = suites["multi_turn"]

    best_decode_case = max(
        generation_cases,
        key=lambda item: case_server_metric(
            item, "server_decode_tokens_per_second"
        )
        or -1.0,
        default=None,
    )
    best_concurrency_case = max(
        concurrency_cases,
        key=lambda item: float(item["output_tokens_per_second"]),
        default=None,
    )
    ttft_by_target = {
        case["target_prompt_tokens"]: case["ttft_seconds"]["p50"]
        for case in ttft_cases
    }
    largest_ttft = ttft_by_target.get(32768)
    smallest_ttft = ttft_by_target.get(100)
    ttft_growth = (
        largest_ttft / smallest_ttft
        if largest_ttft is not None and smallest_ttft and smallest_ttft > 0
        else None
    )
    kv_peaks = [
        value
        for case in all_cases(report)
        if (value := case_gauge(case, "kv_cache_usage")) is not None
    ]
    waiting_peaks = [
        value
        for case in all_cases(report)
        if (value := case_gauge(case, "waiting_requests")) is not None
    ]

    gpu_rows = [
        [
            gpu["index"],
            gpu["name"],
            markdown_number(gpu["memory_total_mib"], 0),
            gpu["driver_version"],
        ]
        for gpu in report["system"]["gpus"]
    ]
    gpu_monitor_rows = []
    for gpu in report["system"]["gpus"]:
        index = gpu["index"]
        samples = [
            item for item in report["gpu_samples"] if item["index"] == index
        ]
        memory = [float(item["memory_used_mib"]) for item in samples]
        utilization = [float(item["utilization_percent"]) for item in samples]
        gpu_monitor_rows.append(
            [
                index,
                len(samples),
                markdown_number(memory[0] if memory else None, 0),
                markdown_number(statistics.fmean(memory) if memory else None, 0),
                markdown_number(max(memory) if memory else None, 0),
                markdown_number(
                    statistics.fmean(utilization) if utilization else None, 1
                ),
                markdown_number(max(utilization) if utilization else None, 0),
            ]
        )
    ttft_rows = [
        [
            case["target_prompt_tokens"],
            case["calibrated_prompt_tokens"],
            f"{case['success_count']}/{case['request_count']}",
            case["error_count"],
            markdown_number(case["ttft_seconds"]["p50"], 2, 1000),
            markdown_number(case["ttft_seconds"]["p95"], 2, 1000),
            markdown_number(case["latency_seconds"]["p50"], 2),
            markdown_number(
                case_server_metric(case, "server_prefill_tokens_per_second"), 1
            ),
            markdown_number(case_gauge(case, "kv_cache_usage"), 1, 100),
            case_gpu_text(case, "peak_memory_used_mib"),
        ]
        for case in ttft_cases
    ]
    generation_rows = [
        [
            case["target_prompt_tokens"],
            case["requested_output_tokens"],
            f"{case['success_count']}/{case['request_count']}",
            case["error_count"],
            markdown_number(case["ttft_seconds"]["p50"], 2, 1000),
            markdown_number(case["latency_seconds"]["p50"], 2),
            markdown_number(
                case_server_metric(case, "server_prefill_tokens_per_second"), 1
            ),
            markdown_number(
                case_server_metric(case, "server_decode_tokens_per_second"), 2
            ),
            markdown_number(
                case["client_decode_tokens_per_second"]["p50"], 2
            ),
            markdown_number(case["output_tokens_per_second"], 2),
        ]
        for case in generation_cases
    ]
    concurrency_rows = [
        [
            case["concurrency"],
            case["request_count"],
            case["success_count"],
            case["error_count"],
            markdown_number(case["ttft_seconds"]["p50"], 2, 1000),
            markdown_number(case["latency_seconds"]["p50"], 2),
            markdown_number(case["requests_per_second"], 3),
            markdown_number(case["output_tokens_per_second"], 2),
            markdown_number(case["total_tokens_per_second"], 2),
            markdown_number(case_gauge(case, "active_requests"), 0),
            markdown_number(case_gauge(case, "waiting_requests"), 0),
            markdown_number(case_gauge(case, "kv_cache_usage"), 1, 100),
        ]
        for case in concurrency_cases
    ]
    max_context_rows = [
        [
            case["target_prompt_tokens"],
            case["calibrated_prompt_tokens"],
            case["requested_output_tokens"],
            f"{case['success_count']}/{case['request_count']}",
            "通过" if case.get("validated") else "失败",
            markdown_number(case["ttft_seconds"]["p50"], 2, 1000),
            markdown_number(case["latency_seconds"]["p50"], 2),
            markdown_number(case_gauge(case, "kv_cache_usage"), 1, 100),
            case_gpu_text(case, "peak_memory_used_mib"),
        ]
        for case in max_context_cases
    ]
    multi_turn_rows = [
        [
            turn["turn"],
            turn["prompt_tokens"],
            turn["completion_tokens"],
            turn["success_count"],
            turn["error_count"],
            markdown_number(turn["ttft_seconds"], 2, 1000),
            markdown_number(turn.get("ttfc_seconds"), 2, 1000),
            markdown_number(turn.get("tpot_seconds"), 2, 1000),
            markdown_number(turn["latency_seconds"], 2),
            markdown_number(turn["decode_tokens_per_second"], 2),
            markdown_number(
                turn["monitoring"].get("prefix_cache_hit_rate"), 1, 100
            ),
            markdown_number(case_gauge(turn, "kv_cache_usage"), 1, 100),
        ]
        for turn in multi_turn
    ]
    timing_rows = []
    for case in (*ttft_cases, *generation_cases, *concurrency_cases, *max_context_cases):
        for field, label in (
            ("ttft_seconds", "TTFT"),
            ("ttfc_seconds", "TTFC"),
            ("tpot_seconds", "TPOT"),
            ("latency_seconds", "E2E"),
        ):
            timing = case.get(field, {})
            timing_rows.append(
                [
                    case["case_id"],
                    label,
                    "ms/token" if field == "tpot_seconds" else "ms",
                    timing.get("count", "-"),
                ]
                + [
                    markdown_number(timing.get(statistic), scale=1000)
                    for statistic in ("mean", "p50", "p95", "p99")
                ]
            )

    failure_lines = (
        [
            f"- `{item.get('stage', 'unknown')}`"
            + (f" / `{item['case_id']}`" if item.get("case_id") else "")
            + f": {item['error']}"
            for item in report["failures"]
        ]
        or ["- 无"]
    )
    best_decode = (
        case_server_metric(best_decode_case, "server_decode_tokens_per_second")
        if best_decode_case
        else None
    )
    best_overall = (
        best_concurrency_case["output_tokens_per_second"]
        if best_concurrency_case
        else None
    )

    sections = [
        "# vLLM 综合性能测试报告",
        "",
        f"- 生成时间（UTC）：`{report['created_at_utc']}`",
        f"- 模型：`{report['server']['model']}`",
        f"- vLLM：`{report['server']['vllm_version']}`",
        f"- 服务最大上下文：`{report['server']['max_model_len']}` tokens",
        "- 请求配置为贪心解码、固定输出长度、关闭 thinking 与 logprobs。",
        "",
        "## 结论摘要",
        "",
        f"- 连续 3 次成功验证的最大目标输入为 **{report['validated_max_context_tokens']} tokens**，校准输入为 **{report.get('validated_calibrated_context_tokens', '-')} tokens**。",
        f"- 生成测试中的最佳服务端 Decode TPS：**{markdown_number(best_decode, 2)} token/s**。",
        f"- 并发测试中的最高 Overall Output TPS：**{markdown_number(best_overall, 2)} token/s**。",
        f"- 32K 相对 100-token prompt 的 TTFT p50 增长：**{markdown_number(ttft_growth, 2)}×**。",
        f"- 全测试 KV cache 峰值：**{markdown_number(max(kv_peaks) if kv_peaks else None, 1, 100)}%**；waiting requests 峰值：**{markdown_number(max(waiting_peaks) if waiting_peaks else None, 0)}**。",
        f"- 记录到的启动、请求或输出完整性问题：**{len(report['failures'])}** 项。",
        "",
        "## 测试环境",
        "",
        (markdown_table(["GPU", "型号", "显存 MiB", "Driver"], gpu_rows) if gpu_rows else
         report["system"].get("gpu_inventory_error") or "未启用本地 GPU 采样。"),
        "",
        "### GPU 监控汇总",
        "",
        markdown_table(
            [
                "GPU",
                "样本数",
                "初始显存 MiB",
                "平均显存 MiB",
                "峰值显存 MiB",
                "平均利用率 %",
                "峰值利用率 %",
            ],
            gpu_monitor_rows,
        ),
        "",
        "采样异常会在下方列出。缺失的监控指标用 - 表示。",
        *[f"- {item}" for item in sorted({
            message
            for case in all_cases(report)
            for message in case.get("monitoring", {}).get("errors", [])
        })],
        "",
        "## TTFT",
        "",
        markdown_table(
            [
                "目标输入",
                "校准输入",
                "成功/请求",
                "错误",
                "TTFT p50 ms",
                "TTFT p95 ms",
                "E2E p50 s",
                "服务 Prefill TPS",
                "KV 峰值 %",
                "显存峰值",
            ],
            ttft_rows,
        ),
        "",
        "## 生成速度",
        "",
        markdown_table(
            [
                "输入",
                "输出",
                "成功/请求",
                "错误",
                "TTFT p50 ms",
                "E2E p50 s",
                "服务 Prefill TPS",
                "服务 Decode TPS",
                "客户端 Decode TPS p50",
                "Overall Output TPS",
            ],
            generation_rows,
        ),
        "",
        "## 并发与 Overall TPS",
        "",
        markdown_table(
            [
                "并发",
                "请求",
                "成功",
                "错误",
                "TTFT p50 ms",
                "E2E p50 s",
                "req/s",
                "Output TPS",
                "Total TPS",
                "Active 峰值",
                "Waiting 峰值",
                "KV 峰值 %",
            ],
            concurrency_rows,
        ),
        "",
        "## 最大上下文",
        "",
        "同一档位的三次请求都须成功，且每次输入用量与校准值相同、输出达到已设预算。",
        "",
        markdown_table(
            [
                "目标输入",
                "校准输入",
                "输出",
                "成功/请求",
                "验证",
                "TTFT p50 ms",
                "E2E p50 s",
                "KV 峰值 %",
                "显存峰值",
            ],
            max_context_rows,
        ),
        "",
        "## 多轮对话",
        "",
        markdown_table(
            [
                "轮次",
                "累计输入",
                "输出",
                "成功",
                "错误",
                "TTFT ms",
                "TTFC ms",
                "TPOT ms/token",
                "E2E s",
                "Decode TPS",
                "Prefix 命中率 %",
                "KV 峰值 %",
            ],
            multi_turn_rows,
        ),
        "",
        "## 客户端延迟分布",
        "",
        markdown_table(
            ["场景", "指标", "单位", "有效样本", "均值", "p50", "p95", "p99"],
            timing_rows,
        ),
        "",
        "## 失败与边界",
        "",
        *failure_lines,
        "",
        "## 指标口径",
        "",
        "- TTFT 从客户端发起请求计到首个非空 reasoning 或正文事件，TTFC 计到首个非空正文事件。",
        "- TPOT 以首末输出事件的时间差除以 `completion_tokens - 1`，单位为 ms/token，反映客户端观察到的流式分片间隔。",
        "- E2E 从客户端发起请求计到收到 `[DONE]`。客户端 Decode TPS 使用 `(completion_tokens - 1) / (E2E - TTFT)`。",
        "- 服务端 Prefill TPS：Prometheus 未缓存 prompt token 增量除以 prefill 时间增量。",
        "- 服务端 Decode TPS：Prometheus generation token 增量除以 decode 时间增量。",
        "- Overall Output TPS：case 内成功请求的 completion token 总数除以墙钟时间。",
        "- Total TPS：case 内 prompt 与 completion token 总数除以墙钟时间。",
        "- 独立性能请求使用唯一 cache_salt；多轮会话固定 session salt，因此只有多轮结果体现前缀复用。",
        "- 延迟分位数基于成功请求的有效数据。TTFT 每档计划采集 10 个样本，尾部估计随样本波动。",
        "",
    ]
    return "\n".join(sections)
