from __future__ import annotations

import csv
import json
import random
from collections import Counter
from pathlib import Path
from typing import Iterator

from .common import (
    DATA_DIR,
    ASSETS_DIR,
    SPLIT_DIR,
    add_bool_arg,
    check_new_outputs,
    ensure_dir,
    iter_tsv_2col,
    normalize_text,
    project_path,
    write_jsonl,
)


RAW_FILES = {
    "corpus": "passage_collection.tsv",
    "train_query": "queries.train.tsv",
    "dev_query": "queries.dev.tsv",
}

CLEAN_FILES = {
    "corpus": "corpus.clean.tsv",
    "train_query": "query.train.clean.tsv",
    "dev_query": "query.dev.clean.tsv",
}

MIN_LEN = {
    "corpus": 5,
    "train_query": 2,
    "dev_query": 2,
}


def clean_one_tsv(
    file_key: str,
    input_path: Path,
    output_path: Path,
    dedup_by_id: bool,
    dedup_by_text: bool,
    max_text_len: int | None,
) -> Counter:
    stats: Counter = Counter()
    seen_ids: set[str] = set()
    seen_texts: set[str] = set()

    ensure_dir(output_path.parent)
    with open(input_path, "r", encoding="utf-8") as fin, open(
        output_path, "x", encoding="utf-8", newline=""
    ) as fout:
        reader = csv.reader(fin, delimiter="\t")
        writer = csv.writer(fout, delimiter="\t", quoting=csv.QUOTE_MINIMAL)

        for row in reader:
            stats["total_rows"] += 1
            if not row:
                stats["empty_row"] += 1
                continue
            if len(row) < 2:
                stats["bad_column_count"] += 1
                continue

            item_id = str(row[0]).strip()
            text = normalize_text("\t".join(row[1:]))
            if not item_id:
                stats["empty_id"] += 1
                continue
            if not text:
                stats["empty_text"] += 1
                continue
            if len(text) < MIN_LEN[file_key]:
                stats["too_short"] += 1
                continue
            if max_text_len is not None and len(text) > max_text_len:
                text = text[:max_text_len]
                stats["truncated"] += 1

            if dedup_by_id:
                if item_id in seen_ids:
                    stats["duplicate_id"] += 1
                    continue
            if dedup_by_text:
                if text in seen_texts:
                    stats["duplicate_text"] += 1
                    continue
                seen_texts.add(text)

            if dedup_by_id:
                seen_ids.add(item_id)
            writer.writerow([item_id, text])
            stats["written_rows"] += 1

    return stats


def run_clean_data(args) -> int:
    input_dir = project_path(args.input_dir)
    output_dir = project_path(args.output_dir)
    report_path = output_dir / args.report_file
    if args.max_text_len is not None and args.max_text_len <= 0:
        raise ValueError("--max-text-len must be positive")
    targets = [output_dir / CLEAN_FILES[key] for key, name in RAW_FILES.items()
               if (input_dir / name).is_file()]
    if not targets:
        raise FileNotFoundError(f"No DuReader TSV files found in {input_dir}")
    check_new_outputs(report_path, *targets)
    ensure_dir(output_dir)

    all_stats: dict[str, Counter] = {}
    for key in ("corpus", "train_query", "dev_query"):
        input_path = input_dir / RAW_FILES[key]
        output_path = output_dir / CLEAN_FILES[key]
        if not input_path.exists():
            print(f"[SKIP] Missing input: {input_path}")
            continue

        print(f"[INFO] Cleaning {input_path} -> {output_path}")
        all_stats[key] = clean_one_tsv(
            file_key=key,
            input_path=input_path,
            output_path=output_path,
            dedup_by_id=args.dedup_by_id,
            dedup_by_text=args.dedup_by_text,
            max_text_len=args.max_text_len,
        )

    with open(report_path, "x", encoding="utf-8") as f:
        f.write("DuReader Retrieval TSV Cleaning Report\n")
        f.write("=" * 50 + "\n\n")
        f.write(f"INPUT_DIR: {input_dir}\n")
        f.write(f"OUTPUT_DIR: {output_dir}\n\n")
        for key in ("corpus", "train_query", "dev_query"):
            if key not in all_stats:
                f.write(f"[{key}] skipped (file not found)\n\n")
                continue
            f.write(f"[{key}]\n")
            for stat_key, value in all_stats[key].items():
                f.write(f"{stat_key}: {value}\n")
            f.write(f"final_output_lines: {all_stats[key]['written_rows']}\n")
            f.write("\n")

    print(f"[DONE] Report: {report_path}")
    return 0


def run_to_pyserini_jsonl(args) -> int:
    input_tsv = project_path(args.input_tsv)
    output_jsonl = project_path(args.output_jsonl)
    ensure_dir(output_jsonl.parent)

    count = 0
    if not input_tsv.is_file():
        raise FileNotFoundError(input_tsv)
    with open(output_jsonl, "x", encoding="utf-8") as fout:
        for docid, text in iter_tsv_2col(input_tsv):
            fout.write(json.dumps({"id": docid, "contents": text}, ensure_ascii=False) + "\n")
            count += 1

    print(f"[DONE] Wrote {count} docs to: {output_jsonl}")
    return 0


def iter_usable_triplets(path: Path, stats: Counter) -> Iterator[tuple[int, dict]]:
    """Inspect and split share the same normalization and rejection rules."""
    with path.open(encoding="utf-8") as stream:
        for line_id, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                stats["bad_json_lines"] += 1
                continue
            if not isinstance(row, dict):
                stats["bad_json_lines"] += 1
                continue
            stats["total_valid_lines"] += 1
            missing = False
            for field in ("query", "positive", "negative"):
                row[field] = normalize_text(row.get(field))
                if not row[field]:
                    missing = True
                    stats[f"empty_{field}"] += 1
            if missing:
                stats["skip_empty_fields"] += 1
                continue
            if row["positive"] == row["negative"]:
                stats["positive_equals_negative"] += 1
                continue
            yield line_id, row


def run_inspect_triplets(args) -> int:
    input_path = project_path(args.input_triplet)
    output_dir = project_path(args.output_dir)
    sample_path = output_dir / "triplet_inspection_samples.jsonl"
    pretty_path = output_dir / "triplet_inspection_pretty.txt"
    report_path = output_dir / "triplet_inspection_report.txt"
    if args.sample_size <= 0:
        raise ValueError("--sample-size must be positive")
    check_new_outputs(sample_path, report_path, *([pretty_path] if args.write_pretty else []))

    rng = random.Random(args.seed)
    sampled: list[dict] = []
    stats: Counter = Counter()
    lengths = {"query": [], "positive": [], "negative": []}
    for line_id, row in iter_usable_triplets(input_path, stats):
        stats["usable_triplets"] += 1
        for field, values in lengths.items():
            values.append(len(row[field]))
        # Reservoir sampling avoids holding the entire corpus in memory.
        if len(sampled) < args.sample_size:
            sampled.append({**row, "line_id": line_id})
        else:
            index = rng.randrange(stats["usable_triplets"])
            if index < args.sample_size:
                sampled[index] = {**row, "line_id": line_id}

    if not sampled:
        raise ValueError(f"No usable triplets found in {input_path}")
    write_jsonl(sample_path, sampled)
    if args.write_pretty:
        with pretty_path.open("x", encoding="utf-8") as f:
            for i, obj in enumerate(sampled, start=1):
                f.write("=" * 100 + "\n")
                f.write(f"SAMPLE #{i}\n")
                for field in ("line_id", "qid", "positive_docid", "positive_score", "negative_docid", "negative_score"):
                    f.write(f"{field}: {obj.get(field, '')}\n")
                for field in lengths:
                    f.write(f"\n[{field.upper()}]\n{obj[field]}\n")

    with report_path.open("x", encoding="utf-8") as f:
        f.write("Triplet Inspection Report\n")
        f.write("=" * 60 + "\n\n")
        f.write(f"INPUT: {input_path}\n")
        f.write(f"OUTPUT_SAMPLE_FILE: {sample_path}\n")
        if args.write_pretty:
            f.write(f"OUTPUT_PRETTY_FILE: {pretty_path}\n")
        f.write(f"OUTPUT_REPORT_FILE: {report_path}\n\n")
        f.write(f"CONFIG\nRANDOM_SEED: {args.seed}\nSAMPLE_SIZE: {args.sample_size}\n\n")
        f.write("STATS\n")
        for key, value in stats.items():
            f.write(f"{key}: {value}\n")
        f.write("\nLENGTH STATS\n")
        for field, values in lengths.items():
            f.write(f"avg_{field}_len: {sum(values) / len(values):.2f}\n")
            f.write(f"min_{field}_len: {min(values)}\n")
            f.write(f"max_{field}_len: {max(values)}\n")

    print(f"[DONE] Sample JSONL: {sample_path}")
    if args.write_pretty:
        print(f"[DONE] Pretty TXT: {pretty_path}")
    print(f"[DONE] Report: {report_path}")
    return 0


def run_split_triplets(args) -> int:
    input_path = project_path(args.input_triplet)
    output_dir = project_path(args.output_dir)
    train_path = output_dir / args.output_train_file
    valid_path = output_dir / args.output_valid_file
    report_path = output_dir / "triplet_split_report.txt"
    if not 0 < args.valid_ratio < 1:
        raise ValueError("--valid-ratio must be between zero and one")
    check_new_outputs(train_path, valid_path, report_path)

    stats: Counter = Counter()
    groups: dict[str, list[dict]] = {}
    seen: set[tuple[str, str, str]] = set()
    for _, row in iter_usable_triplets(input_path, stats):
        query = row["query"]
        if args.dedup:
            key = (query, row["positive"], row["negative"])
            if key in seen:
                stats["duplicate_triplets"] += 1
                continue
            seen.add(key)
        groups.setdefault(query, []).append(row)
        stats["usable_triplets"] += 1

    queries = list(groups)
    if len(queries) < 2:
        raise ValueError("Need at least two distinct normalized queries to split.")
    if args.shuffle:
        random.Random(args.seed).shuffle(queries)
    cutoff = max(1, int(len(queries) * args.valid_ratio))
    valid_queries, train_queries = queries[:cutoff], queries[cutoff:]
    valid_size = sum(len(groups[q]) for q in valid_queries)
    train_size = stats["usable_triplets"] - valid_size

    write_jsonl(train_path, (row for q in train_queries for row in groups[q]))
    write_jsonl(valid_path, (row for q in valid_queries for row in groups[q]))
    with report_path.open("x", encoding="utf-8") as f:
        f.write("Triplet Train/Valid Split Report\n")
        f.write("=" * 60 + "\n\n")
        f.write(f"INPUT: {input_path}\n")
        f.write(f"OUTPUT_TRAIN: {train_path}\n")
        f.write(f"OUTPUT_VALID: {valid_path}\n")
        f.write(f"OUTPUT_REPORT: {report_path}\n\n")
        f.write("CONFIG\n")
        f.write(f"RANDOM_SEED: {args.seed}\n")
        f.write(f"VALID_RATIO: {args.valid_ratio}\n")
        f.write(f"SHUFFLE: {args.shuffle}\n")
        f.write(f"DEDUP: {args.dedup}\n\n")
        f.write("STATS\n")
        for key, value in stats.items():
            f.write(f"{key}: {value}\n")
        f.write("\nSPLIT RESULT\n")
        f.write(f"total_after_clean: {stats['usable_triplets']}\n")
        f.write(f"train_size: {train_size}\n")
        f.write(f"valid_size: {valid_size}\n")
        f.write(f"train_queries: {len(train_queries)}\n")
        f.write(f"valid_queries: {len(valid_queries)}\n")

    print(f"[DONE] Train file: {train_path}")
    print(f"[DONE] Valid file: {valid_path}")
    print(f"[DONE] Report: {report_path}")
    return 0


def add_subcommands(subparsers) -> None:
    clean = subparsers.add_parser("clean-data", help="Clean DuReader Retrieval TSV files.")
    clean.add_argument("--input-dir", default=str(ASSETS_DIR / "datasets/dureader_retrieval"))
    clean.add_argument("--output-dir", default=str(DATA_DIR))
    clean.add_argument("--report-file", default="data_report.txt")
    clean.add_argument("--max-text-len", type=int, default=None)
    add_bool_arg(clean, "dedup_by_id", True, "Deduplicate records by id")
    add_bool_arg(clean, "dedup_by_text", False, "Deduplicate records by text")
    clean.set_defaults(func=run_clean_data)

    convert = subparsers.add_parser("to-pyserini-jsonl", help="Convert corpus TSV to Pyserini JSONL.")
    convert.add_argument("--input-tsv", default=str(DATA_DIR / "corpus.clean.tsv"))
    convert.add_argument("--output-jsonl", default=str(DATA_DIR / "corpus_jsonl/corpus.jsonl"))
    convert.set_defaults(func=run_to_pyserini_jsonl)

    inspect = subparsers.add_parser("inspect-triplets", help="Sample and summarize a triplet JSONL file.")
    inspect.add_argument("--input-triplet", default=str(DATA_DIR / "train_triplet.jsonl"))
    inspect.add_argument("--output-dir", default=str(DATA_DIR / "inspect"))
    inspect.add_argument("--sample-size", type=int, default=100)
    inspect.add_argument("--seed", type=int, default=42)
    add_bool_arg(inspect, "write_pretty", True, "Write a human-readable inspection TXT")
    inspect.set_defaults(func=run_inspect_triplets)

    split = subparsers.add_parser("split-triplets", help="Split normalized queries into disjoint train and validation sets.")
    split.add_argument("--input-triplet", default=str(DATA_DIR / "train_triplet.jsonl"))
    split.add_argument("--output-dir", default=str(SPLIT_DIR))
    split.add_argument("--output-train-file", default="train_triplet_train.jsonl")
    split.add_argument("--output-valid-file", default="train_triplet_valid.jsonl")
    split.add_argument("--valid-ratio", type=float, default=0.02, help="Fraction of unique queries in validation.")
    split.add_argument("--seed", type=int, default=42)
    add_bool_arg(split, "shuffle", True, "Shuffle before splitting")
    add_bool_arg(split, "dedup", True, "Deduplicate by query, positive, and negative")
    split.set_defaults(func=run_split_triplets)
