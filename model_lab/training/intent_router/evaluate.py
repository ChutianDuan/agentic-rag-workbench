"""Compare a local baseline and optional adapter on identical held-out texts."""

import argparse
import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from evaluation.common import percentile, run_path, write_report

from . import DEFAULT_CASES, DEFAULT_MODEL
from .core import PROMPT_HASH, ROUTES, Router, model_source
from .data import load_rows


def latency_percentiles(values: list[float]) -> dict[str, float | None]:
    return {
        f"latency_ms_p{percent}": percentile(values, percent / 100)
        for percent in (50, 95, 99)
    }


def _quality(records: list[dict[str, Any]]) -> dict[str, Any]:
    matrix = {truth: {prediction: 0 for prediction in ROUTES} for truth in ROUTES}
    for record in records:
        matrix[record["expected"]][record["route"]] += 1
    f1 = []
    for route in ROUTES:
        tp = matrix[route][route]
        fp = sum(matrix[other][route] for other in ROUTES if other != route)
        fn = sum(matrix[route][other] for other in ROUTES if other != route)
        denominator = 2 * tp + fp + fn
        f1.append(2 * tp / denominator if denominator else 0.0)
    large_count = sum(matrix["large"].values())
    return {
        "sample_count": len(records), "confusion_matrix_rows_are_truth": matrix,
        "macro_f1": sum(f1) / len(f1) if records else None,
        "large_misrouted_to_small_rate": matrix["large"]["small"] / large_count if large_count else None,
        "small_routing_rate": sum(counts["small"] for counts in matrix.values()) / len(records) if records else None,
    }


def summarize_quality(records: list[dict[str, Any]]) -> dict[str, Any]:
    summary = _quality(records)
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in records:
        if row.get("category"):
            groups[row["category"]].append(row)
    if groups:
        summary["by_category"] = {name: _quality(group) for name, group in groups.items()}
    return summary


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        **summarize_quality(records),
        "fallback_count": sum(row["fallback"] is not None for row in records),
        **latency_percentiles([row["latency_ms"] for row in records]),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--adapter", type=Path)
    parser.add_argument("--input", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--output", type=Path, default=run_path("intent_router", "router-quality.json"))
    parser.add_argument("--device", choices=["auto", "cpu", "cuda:0"], default="auto")
    args = parser.parse_args()
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError(f"Refusing to overwrite {args.output}")
    import gc
    import torch

    torch.set_num_threads(min(4, os.cpu_count() or 1))
    rows = load_rows(args.input)
    report: dict[str, Any] = {
        "input": str(args.input), "provisional_labels": args.input.resolve() == DEFAULT_CASES.resolve(), "runs": {},
        "model": str(args.model), "prompt_hash": PROMPT_HASH,
    }
    if (args.model / "source.json").is_file():
        source = model_source(args.model)
        report["model_source"] = {key: source[key] for key in ("model_id", "revision")}
    if args.adapter:
        report["adapter"] = str(args.adapter)
        report["adapter_metadata"] = json.loads((args.adapter / "router_metadata.json").read_text(encoding="utf-8"))
    for name, adapter in [("baseline", None)] + ([("adapter", args.adapter)] if args.adapter else []):
        router = Router.load(args.model, adapter, args.device)
        router.predict("你好")
        records = []
        for row in rows:
            prediction = router.predict(row["text"])
            records.append({**row, "expected": row["route"], **prediction.__dict__})
        report["runs"][name] = {"device": router.device, "summary": summarize(records), "records": records}
        del router
        gc.collect()
        if args.device != "cpu" and torch.cuda.is_available():
            torch.cuda.empty_cache()
    write_report(report, args.output)
    print(f"Wrote {args.output}", file=sys.stderr)
    print(json.dumps({name: run["summary"] for name, run in report["runs"].items()}, indent=2))


if __name__ == "__main__":
    main()
