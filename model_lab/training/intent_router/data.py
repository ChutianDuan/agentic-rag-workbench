"""Validate JSONL labels, split data, and build assistant-only targets."""

import argparse
import json
import random
import sys
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from evaluation.common import run_path

from .core import MAX_INPUT_TOKENS, ROUTES, messages_for, prompt_ids


def load_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8") as handle:
        return _read_rows(path, handle)


def _read_rows(path: Path, lines: Iterable[str]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    seen: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("Each row must be an object")
            text, route = row.get("text"), row.get("route")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("text must be a nonempty string")
            if not isinstance(route, str) or route not in ROUTES:
                raise ValueError("route must be small or large")
            text = text.strip()
            if text in seen:
                if seen[text] != route:
                    raise ValueError("Conflicting labels for the same text")
                continue
            seen[text] = route
            sample = {"text": text, "route": route}
            category = row.get("category")
            if isinstance(category, str) and category.strip():
                sample["category"] = category.strip()
            rows.append(sample)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{path}:{number}: {exc}") from exc
    if not rows:
        raise ValueError(f"{path}: no valid samples")
    return rows


def split_rows(rows: list[dict[str, str]], seed: int = 42) -> dict[str, list[dict[str, str]]]:
    result: dict[str, list[dict[str, str]]] = {"train": [], "validation": [], "test": []}
    rng = random.Random(seed)
    for route in ROUTES:
        group = [row for row in rows if row["route"] == route]
        if len(group) < 10:
            raise ValueError(f"Need at least 10 unique samples per class; {route} has {len(group)}")
        rng.shuffle(group)
        held_out = max(1, round(len(group) * 0.1))
        result["test"].extend(group[:held_out])
        result["validation"].extend(group[held_out:2 * held_out])
        result["train"].extend(group[2 * held_out:])
    for group in result.values():
        rng.shuffle(group)
    return result


def load_splits(directory: Path) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    train = load_rows(directory / "train.jsonl")
    validation = load_rows(directory / "validation.jsonl")
    test = load_rows(directory / "test.jsonl")
    seen: set[str] = set()
    for rows in (train, validation, test):
        if {row["route"] for row in rows} != set(ROUTES):
            raise ValueError("Every split must contain both classes")
        texts = {row["text"] for row in rows}
        if seen.intersection(texts):
            raise ValueError("Train, validation and test texts must not overlap")
        seen.update(texts)
    return train, validation


def training_example(tokenizer: Any, row: dict[str, str]) -> dict[str, list[int]]:
    prefix = prompt_ids(tokenizer, row["text"])
    full = tokenizer.apply_chat_template(
        messages_for(row["text"]) + [{"role": "assistant", "content": row["route"]}],
        tokenize=True, add_generation_prompt=False, return_dict=False,
    )
    if full[:len(prefix)] != prefix:
        raise ValueError("Chat template's training and inference prefixes differ")
    try:
        end = full.index(tokenizer.eos_token_id, len(prefix)) + 1
    except ValueError as exc:
        raise ValueError("Chat template is missing the assistant EOS token") from exc
    full = full[:end]
    if len(full) > MAX_INPUT_TOKENS:
        raise ValueError("Training example exceeds 1024 tokens; shorten it explicitly")
    return {
        "input_ids": full,
        "attention_mask": [1] * len(full),
        "labels": [-100] * len(prefix) + full[len(prefix):],
    }


class LabelCollator:
    def __init__(self, pad_token_id: int) -> None:
        self.pad_token_id = pad_token_id

    def __call__(self, examples: list[dict[str, list[int]]]) -> dict[str, Any]:
        import torch

        length = max(len(row["input_ids"]) for row in examples)
        return {
            key: torch.tensor([
                row[key] + [pad] * (length - len(row[key])) for row in examples
            ], dtype=torch.long)
            for key, pad in [("input_ids", self.pad_token_id), ("attention_mask", 0), ("labels", -100)]
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=run_path("intent_router", "splits"))
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    rows = load_rows(args.input)
    splits = split_rows(rows, args.seed)
    args.output.mkdir(parents=True, exist_ok=False)
    for name, group in splits.items():
        with (args.output / f"{name}.jsonl").open("x", encoding="utf-8") as handle:
            for row in group:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    manifest = {
        "source": str(args.input.resolve()), "seed": args.seed,
        "unique_samples": len(rows),
        "counts": {name: dict(Counter(row["route"] for row in group)) for name, group in splits.items()},
    }
    (args.output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {args.output}", file=sys.stderr)
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
