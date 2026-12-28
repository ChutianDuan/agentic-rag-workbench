"""K&K exact JSON grading, paired robustness, and archived report rendering."""

from __future__ import annotations

import json
import statistics
from collections.abc import Iterable
from typing import Any

from .common import summarize
from .kk_data import CONDITIONS, CONDITION_LABELS, PEOPLE_COUNTS, PERTURBED_CONDITIONS


VALID_ROLES = {"knight", "knave"}


class DuplicateKeyError(ValueError):
    pass


def parse_final_answer(
    text: str, expected: dict[str, str]
) -> dict[str, Any]:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise DuplicateKeyError(f"duplicate key: {key}")
            result[key] = value
        return result

    parsed: Any = None
    errors: list[str] = []
    try:
        candidate = json.loads(text.strip(), object_pairs_hook=reject_duplicates)
        # Invalid numbers and unpaired surrogates must not break the final UTF-8 report.
        json.dumps(candidate, ensure_ascii=False, allow_nan=False).encode("utf-8")
        parsed = candidate
    except (ValueError, RecursionError) as exc:
        errors.append(str(exc))

    if not errors and not isinstance(parsed, dict):
        errors.append("top-level JSON value must be an object")

    person_correct_count = 0
    if isinstance(parsed, dict):
        for name, role in expected.items():
            if parsed.get(name) == role:
                person_correct_count += 1
        expected_names = set(expected)
        actual_names = set(parsed)
        missing = sorted(expected_names - actual_names)
        extra = sorted(actual_names - expected_names)
        invalid_values = sorted(
            name
            for name, value in parsed.items()
            if not isinstance(value, str) or value not in VALID_ROLES
        )
        if missing:
            errors.append(f"missing names: {', '.join(missing)}")
        if extra:
            errors.append(f"extra names: {', '.join(extra)}")
        if invalid_values:
            errors.append(f"invalid role values: {', '.join(invalid_values)}")

    valid_output = not errors
    puzzle_correct = bool(valid_output and parsed == expected)
    return {
        "valid_output": valid_output,
        "puzzle_correct": puzzle_correct,
        "parsed_answer": parsed if isinstance(parsed, dict) else None,
        "parse_error": "; ".join(errors) if errors else None,
        "person_correct_count": person_correct_count,
        "person_count": len(expected),
        "person_accuracy": (
            person_correct_count / len(expected) if expected else 0.0
        ),
    }


def summarize_values(
    records: Iterable[dict[str, Any]], field: str, *, allow_zero: bool = False
) -> dict[str, float | int | None]:
    return summarize(
        float(value)
        for record in records
        if type(value := record.get(field)) in (int, float)
        and (value > 0 or (allow_zero and value == 0))
    )


def aggregate_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    request_count = len(records)
    successful = [record for record in records if record["request_ok"]]
    success_count = len(successful)
    error_count = request_count - success_count
    valid_count = sum(bool(record["valid_output"]) for record in records)
    correct_count = sum(bool(record["puzzle_correct"]) for record in records)
    person_count = sum(int(record["person_count"]) for record in records)
    person_correct = sum(
        int(record["person_correct_count"]) for record in records
    )
    format_invalid_count = sum(
        bool(record["request_ok"]) and not bool(record["valid_output"])
        for record in records
    )
    length_finish_count = sum(
        record.get("finish_reason") == "length" for record in successful
    )
    return {
        "request_count": request_count,
        "success_count": success_count,
        "error_count": error_count,
        "valid_output_count": valid_count,
        "invalid_output_count": request_count - valid_count,
        "format_invalid_response_count": format_invalid_count,
        "length_finish_count": length_finish_count,
        "puzzle_correct_count": correct_count,
        "person_correct_count": person_correct,
        "person_count": person_count,
        "puzzle_accuracy": correct_count / request_count if request_count else None,
        "person_accuracy": person_correct / person_count if person_count else None,
        "output_validity_rate": valid_count / request_count if request_count else None,
        "invalid_output_rate": (
            (request_count - valid_count) / request_count if request_count else None
        ),
        "request_error_rate": error_count / request_count if request_count else None,
        "response_format_invalid_rate": (
            format_invalid_count / success_count if success_count else None
        ),
        "length_finish_rate": (
            length_finish_count / success_count if success_count else None
        ),
        "timing": {
            **{
                field: summarize_values(successful, field, allow_zero=True)
                for field in ("ttft_ms", "ttfc_ms", "tpot_ms", "e2e_ms")
            },
            "decode_tokens_per_second": summarize_values(
                successful, "decode_tokens_per_second"
            ),
        },
        "tokens": {
            "prompt_tokens": sum(int(record["prompt_tokens"]) for record in records),
            "completion_tokens": sum(
                int(record["completion_tokens"]) for record in records
            ),
            "total_tokens": sum(int(record["total_tokens"]) for record in records),
        },
    }


def calculate_results(records: list[dict[str, Any]]) -> dict[str, Any]:
    # Report both full traffic and the subset with enough generation budget.
    results = _summarize_groups(records)
    results["non_truncated"] = _summarize_groups(
        [record for record in records if _is_non_truncated(record)]
    )
    return results


def _is_non_truncated(record: dict[str, Any]) -> bool:
    return record["request_ok"] and record.get("finish_reason") != "length"


def _summarize_groups(records: list[dict[str, Any]]) -> dict[str, Any]:
    overall = aggregate_records(records)
    by_condition = {
        condition: aggregate_records(
            [record for record in records if record["condition"] == condition]
        )
        for condition in CONDITIONS
    }
    by_difficulty = {
        str(num_people): aggregate_records(
            [
                record
                for record in records
                if record["num_people"] == num_people
            ]
        )
        for num_people in PEOPLE_COUNTS
    }
    matrix: dict[str, dict[str, float | None]] = {}
    for condition in CONDITIONS:
        matrix[condition] = {}
        for num_people in PEOPLE_COUNTS:
            scores = [
                int(record["puzzle_correct"])
                for record in records
                if record["condition"] == condition and record["num_people"] == num_people
            ]
            matrix[condition][str(num_people)] = statistics.fmean(scores) if scores else None

    clean_accuracy = by_condition["clean"]["puzzle_accuracy"]
    perturb_accuracies = [
        by_condition[condition]["puzzle_accuracy"]
        for condition in PERTURBED_CONDITIONS
    ]
    mean_perturbed = (
        statistics.fmean(
            float(value) for value in perturb_accuracies if value is not None
        )
        if all(value is not None for value in perturb_accuracies)
        else None
    )
    condition_deltas: dict[str, float | None] = {"clean": None}
    for condition in PERTURBED_CONDITIONS:
        accuracy = by_condition[condition]["puzzle_accuracy"]
        condition_deltas[condition] = (
            (float(accuracy) - float(clean_accuracy)) * 100
            if accuracy is not None and clean_accuracy is not None
            else None
        )
    average_change = (
        (mean_perturbed - clean_accuracy) * 100
        if mean_perturbed is not None and clean_accuracy is not None
        else None
    )
    robustness = (
        mean_perturbed / float(clean_accuracy)
        if mean_perturbed is not None
        and clean_accuracy is not None
        and clean_accuracy > 0
        else None
    )

    clean_by_pair = {
        record["paired_id"]: record
        for record in records
        if record["condition"] == "clean"
    }
    conditional: dict[str, dict[str, Any]] = {}
    for condition in PERTURBED_CONDITIONS:
        perturbed_by_pair = {
            record["paired_id"]: record
            for record in records
            if record["condition"] == condition
        }
        eligible = [
            paired_id
            for paired_id, clean_record in clean_by_pair.items()
            if paired_id in perturbed_by_pair
            and clean_record["puzzle_correct"]
        ]
        retained = sum(
            bool(perturbed_by_pair[paired_id]["puzzle_correct"])
            for paired_id in eligible
        )
        conditional[condition] = {
            "paired_clean_correct_count": len(eligible),
            "perturbed_still_correct_count": retained,
            "conditional_robustness": retained / len(eligible) if eligible else None,
        }

    for condition in CONDITIONS:
        by_condition[condition]["delta_vs_clean_pp"] = condition_deltas[condition]
        by_condition[condition]["conditional_robustness"] = (
            conditional.get(condition, {}).get("conditional_robustness")
        )

    undefined_reason = None
    if clean_accuracy is None:
        undefined_reason = "No scored clean examples"
    elif clean_accuracy == 0:
        undefined_reason = "Clean Accuracy is zero"
    elif mean_perturbed is None:
        undefined_reason = "At least one perturbation has no scored examples"

    return {
        "overall": overall,
        "by_condition": by_condition,
        "by_difficulty": by_difficulty,
        "accuracy_matrix": matrix,
        "robustness": {
            "clean_accuracy": clean_accuracy,
            "mean_perturbed_accuracy": mean_perturbed,
            "robustness_score": robustness,
            "average_accuracy_change_pp": average_change,
            "undefined_reason": undefined_reason,
        },
        "conditional_robustness": conditional,
    }


def format_percent(value: Any) -> str:
    return "—" if value is None else f"{float(value) * 100:.2f}%"


def _format_pp(value: Any) -> str:
    return "—" if value is None else f"{float(value):+.2f}"


def _format_number(value: Any, digits: int = 2) -> str:
    return "—" if value is None else f"{float(value):.{digits}f}"


def render_markdown(report: dict[str, Any]) -> str:
    server = report["server"]
    dataset = report["dataset"]
    generation = report["generation"]
    lines = [
        "# K&K 逻辑推理鲁棒性 Benchmark 报告",
        "",
        f"- 状态：{report['status']}",
        f"- 生成时间（UTC）：{report['created_at_utc']}",
        f"- 模型：{server.get('model')}",
        f"- vLLM：{server.get('vllm_version') or 'unknown'}",
        f"- 服务：{server.get('base_url')}",
        f"- Profile：{dataset.get('profile')}",
        f"- Thinking：{'开启' if generation.get('thinking_enabled') else '关闭'}",
        (
            f"- 生成参数：temperature={generation.get('temperature')}，"
            f"top_p={generation.get('top_p')}，"
            f"max_tokens={generation.get('max_tokens')}，"
            f"seed={generation.get('seed')}，"
            f"concurrency={generation.get('concurrency')}"
        ),
        "",
        "## 数据集",
        "",
        (
            f"- Clean：{dataset.get('clean', {}).get('repo_id')} @ "
            f"{dataset.get('clean', {}).get('resolved_revision') or dataset.get('clean', {}).get('requested_revision')}"
        ),
        (
            f"- Perturbed：{dataset.get('perturbed', {}).get('repo_id')} @ "
            f"{dataset.get('perturbed', {}).get('resolved_revision') or dataset.get('perturbed', {}).get('requested_revision')}"
        ),
        "- Split：test；模型输入只包含 quiz 字段。",
        "",
    ]
    if report.get("results") is None:
        lines.extend(["## 失败", ""])
        lines.extend(
            f"- {failure.get('error')}" for failure in report.get("failures", [])
        )
        return "\n".join(lines) + "\n"

    full = report["results"]
    if "non_truncated" not in full:
        # Recalculate archived reports from their original per-request records.
        full = calculate_results(report["requests"])
    overall = full["overall"]
    results = full["non_truncated"]
    scored = results["overall"]
    robustness = results["robustness"]
    accuracies = {
        num: summary["puzzle_accuracy"]
        for num, summary in results["by_difficulty"].items()
        if summary["puzzle_accuracy"] is not None
    }
    lowest_accuracy = min(accuracies.values(), default=None)
    deltas = {
        condition: results["by_condition"][condition]["delta_vs_clean_pp"]
        for condition in PERTURBED_CONDITIONS
        if results["by_condition"][condition]["delta_vs_clean_pp"] is not None
    }
    lowest_delta = min(deltas.values(), default=0)
    lines.extend(
        [
            "## 结论摘要（未截断答题质量）",
            "",
            (
                f"共 {overall['request_count']} 题，排除 {overall['error_count']} 次请求失败和 "
                f"{overall['length_finish_count']} 次长度截断，剩余 **{scored['request_count']} 题**。"
                "未截断的格式错误仍计入分母。无样本或无法计算的指标以 — 表示。"
            ),
            "",
            "| 评分范围 | 整题正确数 | 整题准确率 | 角色正确数 | 逐人准确率 |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for label, metrics in (("未截断", scored), ("全量参考", overall)):
        if not metrics["request_count"]:
            lines.append(f"| {label} | 无样本 | — | 无样本 | — |")
            continue
        lines.append(
            f"| {label} | {metrics['puzzle_correct_count']}/{metrics['request_count']} | "
            f"{format_percent(metrics['puzzle_accuracy'])} | "
            f"{metrics['person_correct_count']}/{metrics['person_count']} | "
            f"{format_percent(metrics['person_accuracy'])} |"
        )
    lines.extend(
        [
            "",
            (
                f"- 未截断样本中有 {scored['format_invalid_response_count']} 题格式无效。"
                "各组保留下来的题目难度可能不同，准确率仅描述该组未截断样本。"
            ),
            (
                f"- 未截断样本的鲁棒性得分为 {format_percent(robustness['robustness_score'])}，"
                f"平均准确率变化为 {_format_pp(robustness['average_accuracy_change_pp'])} pp。"
                if robustness["robustness_score"] is not None
                else "- 原题准确率为零或有组缺少样本，无法计算完整鲁棒性得分。"
            ),
        ]
    )
    if lowest_accuracy is not None:
        groups = "、".join(
            f"{num}P" for num, accuracy in accuracies.items() if accuracy == lowest_accuracy
        )
        lines.append(
            f"- 整题准确率最低的人数档为 {groups}，准确率为 {format_percent(lowest_accuracy)}。"
        )
    if lowest_delta < 0:
        conditions = "、".join(
            CONDITION_LABELS[name] for name, delta in deltas.items() if delta == lowest_delta
        )
        lines.append(
            f"- 相对 Clean 降幅最大的扰动为 {conditions}，下降 {abs(lowest_delta):.2f} 个百分点。"
        )

    lines.extend(
        [
            "",
            "## Condition × 人数主结果矩阵（未截断整题准确率）",
            "",
            "| Condition | 2P | 3P | 4P | 5P | 6P | 7P | 8P | Overall |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for condition in CONDITIONS:
        matrix = results["accuracy_matrix"][condition]
        row = [
            CONDITION_LABELS[condition],
            *[format_percent(matrix[str(num)]) for num in PEOPLE_COUNTS],
            format_percent(
                results["by_condition"][condition]["puzzle_accuracy"]
            ),
        ]
        lines.append("| " + " | ".join(row) + " |")

    lines.extend(
        [
            "",
            "## 扰动鲁棒性（未截断）",
            "",
            "| Condition | 未截断/总题数 | Puzzle Acc. | Person Acc. | Invalid | Δ vs Clean (pp) | Conditional Robustness |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for condition in CONDITIONS:
        summary = results["by_condition"][condition]
        lines.append(
            "| "
            + " | ".join(
                [
                    CONDITION_LABELS[condition],
                    f"{summary['request_count']}/{full['by_condition'][condition]['request_count']}",
                    format_percent(summary["puzzle_accuracy"]),
                    format_percent(summary["person_accuracy"]),
                    format_percent(summary["invalid_output_rate"]),
                    _format_pp(summary["delta_vs_clean_pp"]),
                    format_percent(summary["conditional_robustness"]),
                ]
            )
            + " |"
        )

    lines.extend(
        [
            "",
            "## 难度曲线",
            "",
            "准确率与格式错误率使用未截断样本，延迟与速度使用所有成功请求中有对应指标的样本。",
            "",
            "| 人数 | 未截断/总题数 | Puzzle Acc. | Person Acc. | Invalid | "
            "TTFT P50 (ms) | TTFC P50 (ms) | TPOT P50 (ms/token) | E2E P50 (ms) | Decode TPS P50 |",
            "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for num_people in PEOPLE_COUNTS:
        summary = results["by_difficulty"][str(num_people)]
        all_people = full["by_difficulty"][str(num_people)]
        timing = all_people["timing"]
        lines.append(
            "| "
            + " | ".join(
                [
                    f"{num_people}P",
                    f"{summary['request_count']}/{all_people['request_count']}",
                    format_percent(summary["puzzle_accuracy"]),
                    format_percent(summary["person_accuracy"]),
                    format_percent(summary["invalid_output_rate"]),
                    _format_number(timing["ttft_ms"]["p50"]),
                    _format_number(timing.get("ttfc_ms", {}).get("p50")),
                    _format_number(timing.get("tpot_ms", {}).get("p50")),
                    _format_number(timing["e2e_ms"]["p50"]),
                    _format_number(
                        timing["decode_tokens_per_second"]["p50"]
                    ),
                ]
            )
            + " |"
        )

    lines.extend(
        [
            "",
            "## 全量输出有效性与请求统计",
            "",
            f"- request_count：{overall['request_count']}",
            f"- success_count：{overall['success_count']}",
            f"- error_count：{overall['error_count']}",
            f"- valid_output_count：{overall['valid_output_count']}",
            f"- invalid_output_count：{overall['invalid_output_count']}",
            f"- 请求失败率为 {format_percent(overall['request_error_rate'])}。",
            (
                f"- 成功响应中的格式错误率："
                f"{format_percent(overall['response_format_invalid_rate'])}"
            ),
            (
                f"- 成功响应中的长度截断：{overall.get('length_finish_count', '—')} 个"
                f"（{format_percent(overall.get('length_finish_rate'))}）"
            ),
            "",
            "### 成功请求的延迟与生成速度",
            "",
            "| 指标 | 样本 | 平均 | P50 | P95 | P99 |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for field, label in (
        ("ttft_ms", "TTFT (ms)"),
        ("ttfc_ms", "TTFC (ms)"),
        ("tpot_ms", "TPOT (ms/token)"),
        ("e2e_ms", "E2E (ms)"),
        ("decode_tokens_per_second", "Decode TPS"),
    ):
        summary = overall["timing"].get(field, {})
        values = [_format_number(summary.get(key)) for key in ("mean", "p50", "p95", "p99")]
        row = [label, str(summary.get("count", 0)), *values]
        lines.append("| " + " | ".join(row) + " |")

    invalid_examples = [
        record
        for record in report["requests"]
        if _is_non_truncated(record) and not record["valid_output"]
    ][:10]
    if invalid_examples:
        lines.extend(["", "## 未截断的无效输出样例", ""])
        for record in invalid_examples:
            detail = record["error"] or record["parse_error"] or "unknown"
            preview = record["raw_response"].replace("\n", " ")[:240].replace("`", "\\`")
            lines.append(
                f"- {record['sample_id']}：{detail}；输出：{preview or '（空）'}"
            )

    lines.extend(
        [
            "",
            "## 指标定义",
            "",
            "- 评分只纳入请求成功且 `finish_reason` 不为 `length` 的题目。即使已有正文，因长度上限结束的请求也排除。全量参考保留所有请求。",
            "- Puzzle Accuracy 要求所有角色均正确。Person Accuracy 为该范围内正确角色数除以标准角色总数。",
            "- Invalid 为未截断样本中的格式错误率。Δ 比较各组与 Clean 的整题准确率，单位为百分点。",
            "- 鲁棒性得分为六类扰动平均准确率除以 Clean 准确率，要求各组均有样本且 Clean 准确率大于零。",
            "- Conditional Robustness 只比较原题与扰动题均未截断的成功配对，统计原题答对后扰动题仍答对的比例。",
            "- TTFT 从请求发送到首个含非空 content 或 reasoning 的流式事件。TTFC 计时到首个含非空 content 的事件，最终评分解析 content。",
            "- TPOT 用首末输出事件的时间差除以输出 token 数减一，反映客户端观察到的平均生成间隔。缺少输出 token 数或可观察的生成间隔时留空。",
            "- E2E 从请求发送计时到流式响应结束。每项汇总使用成功请求中有该指标的样本。",
        ]
    )
    return "\n".join(lines) + "\n"
