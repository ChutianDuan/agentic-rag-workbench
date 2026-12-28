from __future__ import annotations

import json
import math
from collections import defaultdict
from typing import Iterator

from .common import (
    QUERY_PROMPT,
    RUN_DIR,
    SPLIT_DIR,
    add_bool_arg,
    check_new_outputs,
    encode_texts,
    format_doc,
    format_query,
    get_topk_indices,
    iter_jsonl,
    load_triplets,
    normalize_prefix,
    normalize_text,
    project_path,
    set_seed,
    write_json,
    write_jsonl,
)
from .model import load_embedding_model


def build_query_groups(triplets: list[dict]):
    grouped = defaultdict(lambda: {"positives": {}, "bm25_negatives": {}})
    for row in triplets:
        group = grouped[row["query"]]
        group["positives"][row["positive"]] = None
        group["bm25_negatives"][row["negative"]] = None
    return grouped


def load_extra_corpus_texts(path: str) -> Iterator[str]:
    if not path:
        return
    for row in iter_jsonl(project_path(path)):
        text = ""
        for key in ("text", "content", "contents", "doc", "document", "body"):
            if key in row:
                text = normalize_text(row[key])
                break
        if text:
            yield text


def build_corpus(train_triplets: list[dict], extra_corpus_path: str):
    text_to_id: dict[str, int] = {}
    id_to_text: list[str] = []

    def add_text(text: str) -> None:
        text = normalize_text(text)
        if text and text not in text_to_id:
            text_to_id[text] = len(id_to_text)
            id_to_text.append(text)

    for text in load_extra_corpus_texts(extra_corpus_path):
        add_text(text)
    for row in train_triplets:
        add_text(row["positive"])
        add_text(row["negative"])

    return text_to_id, id_to_text


def run_mine_hard_negatives(args) -> int:
    import numpy as np
    import torch

    if args.topk < 1 or args.num_hard_neg_per_query < 1 or args.max_positives_per_query < 1:
        raise ValueError("--topk, --num-hard-neg-per-query, and --max-positives-per-query must be positive.")
    if args.batch_size <= 0 or args.max_seq_length <= 0:
        raise ValueError("--batch-size and --max-seq-length must be positive.")
    if not math.isfinite(args.max_hard_gap) or args.max_hard_gap < 0:
        raise ValueError("--max-hard-gap must be a finite, non-negative number.")

    set_seed(args.seed)

    train_path = project_path(args.train_triplet_path)
    output_hard = project_path(args.output_hard_path)
    output_mixed = project_path(args.output_mixed_path)
    output_stats = project_path(args.output_stats_path)
    check_new_outputs(output_hard, output_mixed, output_stats)

    device = args.device
    if device == "auto":
        device = "cuda:0" if torch.cuda.is_available() else "cpu"

    train_triplets = load_triplets(str(train_path))
    grouped = build_query_groups(train_triplets)
    text_to_id, id_to_text = build_corpus(train_triplets, args.extra_corpus_path)
    corpus_texts = [format_doc(text, args.doc_prompt) for text in id_to_text]

    print(f"[Train Triplets] {len(train_triplets)}")
    print(f"[Unique Queries] {len(grouped)}")
    print(f"[Corpus Size] {len(corpus_texts)}")
    print(f"[Device] {device}")

    model = load_embedding_model(args.teacher_model_path, device=device, max_seq_length=args.max_seq_length)

    print("[Encode Corpus]")
    doc_emb = encode_texts(np, model, corpus_texts, args.batch_size, args.normalize_embeddings)

    query_list = list(grouped.keys())
    query_texts = [format_query(q, args.query_prompt) for q in query_list]
    print("[Encode Queries]")
    query_emb = encode_texts(np, model, query_texts, args.batch_size, args.normalize_embeddings)

    hard_rows: list[dict] = []
    mined_query_count = 0
    fallback_count = 0

    for i, query in enumerate(query_list):
        info = grouped[query]
        positives = list(info["positives"])
        bm25_negatives = list(info["bm25_negatives"])

        pos_ids = {text_to_id[p] for p in positives if p in text_to_id}
        scores = np.dot(doc_emb, query_emb[i])
        top_idx = get_topk_indices(np, scores, args.topk)

        pos_score = max((float(scores[idx]) for idx in pos_ids), default=None)
        selected_negs: list[dict] = []
        selected_neg_texts: set[str] = set()

        for rank, idx in enumerate(top_idx.tolist(), start=1):
            if idx in pos_ids:
                continue
            neg_text = id_to_text[idx]
            neg_score = float(scores[idx])
            if pos_score is not None:
                if args.skip_if_score_ge_positive and neg_score >= pos_score:
                    continue
                if pos_score - neg_score > args.max_hard_gap:
                    continue

            selected_negs.append(
                {
                    "negative": neg_text,
                    "negative_rank": rank,
                    "negative_score": neg_score,
                    "positive_score": pos_score,
                    "negative_source": "embedding_topk",
                }
            )
            selected_neg_texts.add(neg_text)
            if len(selected_negs) >= args.num_hard_neg_per_query:
                break

        if len(selected_negs) < args.num_hard_neg_per_query:
            for neg in bm25_negatives:
                if neg in selected_neg_texts or neg in info["positives"]:
                    continue
                selected_negs.append(
                    {
                        "negative": neg,
                        "negative_rank": -1,
                        "negative_score": None,
                        "positive_score": pos_score,
                        "negative_source": "bm25_fallback",
                    }
                )
                selected_neg_texts.add(neg)
                fallback_count += 1
                if len(selected_negs) >= args.num_hard_neg_per_query:
                    break

        if selected_negs:
            mined_query_count += 1

        for positive in positives[: args.max_positives_per_query]:
            for neg_item in selected_negs:
                if positive == neg_item["negative"]:
                    continue
                hard_rows.append(
                    {
                        "query": query,
                        "positive": positive,
                        "negative": neg_item["negative"],
                        "stage": "stage2_bootstrap",
                        "negative_source": neg_item["negative_source"],
                        "negative_rank": neg_item["negative_rank"],
                        "negative_score": neg_item["negative_score"],
                        "positive_score": neg_item["positive_score"],
                        "teacher_model_path": args.teacher_model_path,
                    }
                )

        if args.progress_every and ((i + 1) % args.progress_every == 0 or (i + 1) == len(query_list)):
            print(f"[Mining] {i + 1}/{len(query_list)}")

    # Queries, positives and selected negatives are already unique within each group.
    write_jsonl(output_hard, hard_rows)

    mixed_rows: list[dict] = []
    if args.append_original_train:
        mixed_rows.extend(train_triplets)
    mixed_rows.extend(hard_rows)

    dedup_mixed: dict[tuple[str, str, str], dict] = {}
    for row in mixed_rows:
        key = (row["query"], row["positive"], row["negative"])
        dedup_mixed.setdefault(key, row)
    mixed_rows = list(dedup_mixed.values())
    write_jsonl(output_mixed, mixed_rows)

    stats = {
        "teacher_model_path": args.teacher_model_path,
        "train_triplets": len(train_triplets),
        "unique_queries": len(grouped),
        "corpus_size": len(corpus_texts),
        "mined_queries": mined_query_count,
        "hard_rows": len(hard_rows),
        "mixed_rows": len(mixed_rows),
        "fallback_count": fallback_count,
        "topk": args.topk,
        "num_hard_neg_per_query": args.num_hard_neg_per_query,
        "max_hard_gap": args.max_hard_gap,
    }
    write_json(output_stats, stats)

    print(json.dumps(stats, ensure_ascii=False, indent=2))
    print(f"[DONE] Hard negatives: {output_hard}")
    print(f"[DONE] Mixed train: {output_mixed}")
    print(f"[DONE] Stats: {output_stats}")
    return 0


def add_subcommands(subparsers) -> None:
    parser = subparsers.add_parser("mine-hard-negatives", help="Mine stage2 hard negatives with a teacher model.")
    parser.add_argument("--teacher-model-path", default=str(RUN_DIR / "stage1/final"))
    parser.add_argument("--train-triplet-path", default=str(SPLIT_DIR / "train_triplet_train.jsonl"))
    parser.add_argument("--extra-corpus-path", default="")
    parser.add_argument("--output-hard-path", default=str(SPLIT_DIR / "stage2_train_hard.jsonl"))
    parser.add_argument("--output-mixed-path", default=str(SPLIT_DIR / "stage2_train_mixed.jsonl"))
    parser.add_argument("--output-stats-path", default=str(SPLIT_DIR / "stage2_mining_stats.json"))
    parser.add_argument("--query-prompt", type=normalize_prefix, default=QUERY_PROMPT)
    parser.add_argument("--doc-prompt", type=normalize_prefix, default="")
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--max-seq-length", type=int, default=256)
    parser.add_argument("--device", default="auto")
    add_bool_arg(parser, "normalize_embeddings", True, "Normalize embeddings before scoring")
    parser.add_argument("--topk", type=int, default=50)
    parser.add_argument("--num-hard-neg-per-query", type=int, default=3)
    parser.add_argument("--max-positives-per-query", type=int, default=2)
    parser.add_argument("--max-hard-gap", type=float, default=0.15, help="Maximum positive-minus-negative score gap for embedding candidates.")
    add_bool_arg(parser, "skip_if_score_ge_positive", True, "Skip negatives scoring above the positive")
    add_bool_arg(parser, "append_original_train", True, "Append original train triplets to mixed output")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--progress-every", type=int, default=500)
    parser.set_defaults(func=run_mine_hard_negatives)
