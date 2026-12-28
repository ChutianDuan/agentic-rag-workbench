from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import defaultdict
from importlib.metadata import version
from pathlib import Path

from .common import (
    ASSETS_DIR,
    QUERY_PROMPT,
    RUN_DIR,
    SPLIT_DIR,
    add_bool_arg,
    check_new_outputs,
    encode_texts,
    ensure_dir,
    format_doc,
    format_query,
    get_topk_indices,
    load_triplets,
    normalize_prefix,
    normalize_text,
    project_path,
    set_seed,
    write_json,
)


def build_pseudo_retrieval_set(triplets: list[dict], query_prompt: str, doc_prompt: str):
    doc_to_id: dict[str, int] = {}
    id_to_doc: list[str] = []
    corpus_texts: list[str] = []

    def add_doc(text: str) -> int:
        text = normalize_text(text)
        if text not in doc_to_id:
            doc_to_id[text] = len(id_to_doc)
            id_to_doc.append(text)
            corpus_texts.append(format_doc(text, doc_prompt))
        return doc_to_id[text]

    grouped: dict[str, set[int]] = defaultdict(set)
    query_ids: dict[str, int] = {}
    triplet_indices: list[tuple[int, int, int]] = []
    for row in triplets:
        query = normalize_text(row["query"])
        query_id = query_ids.setdefault(query, len(query_ids))
        positive_id = add_doc(row["positive"])
        negative_id = add_doc(row["negative"])
        grouped[query].add(positive_id)
        triplet_indices.append((query_id, positive_id, negative_id))

    queries = [
        {
            "raw_query": query,
            "query_text": format_query(query, query_prompt),
            "positive_docids": positive_ids,
        }
        for query, positive_ids in grouped.items()
    ]
    return {
        "corpus_texts": corpus_texts,
        "id_to_doc": id_to_doc,
        "queries": queries,
        "triplet_indices": triplet_indices,
        "num_conflicting_triplets": sum(
            neg in queries[q]["positive_docids"] for q, _, neg in triplet_indices
        ),
    }


def recall_at_k(ranked_docids: list[int], positive_docids: set[int], k: int) -> float:
    """Return the hit rate used by the historical Recall@K field."""
    return 1.0 if any(docid in positive_docids for docid in ranked_docids[:k]) else 0.0


def mrr_at_k(ranked_docids: list[int], positive_docids: set[int], k: int) -> float:
    for rank, docid in enumerate(ranked_docids[:k], start=1):
        if docid in positive_docids:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(ranked_docids: list[int], positive_docids: set[int], k: int) -> float:
    dcg = 0.0
    for i, docid in enumerate(ranked_docids[:k]):
        if docid in positive_docids:
            dcg += 1.0 / math.log2(i + 2)

    ideal_hits = min(len(positive_docids), k)
    if ideal_hits == 0:
        return 0.0
    idcg = sum(1.0 / math.log2(i + 2) for i in range(ideal_hits))
    return dcg / idcg if idcg > 0 else 0.0


def encode_candidates(np, model, pseudo_data: dict, args):
    # Shared by both metrics. Rows follow insertion order in the validation file.
    queries = [row["query_text"] for row in pseudo_data["queries"]]
    query_emb = encode_texts(np, model, queries, args.batch_size, args.normalize_embeddings)
    doc_emb = encode_texts(np, model, pseudo_data["corpus_texts"], args.batch_size, args.normalize_embeddings)
    if query_emb.shape[1] != doc_emb.shape[1]:
        raise ValueError("Query and document embedding dimensions differ.")
    return query_emb, doc_emb, np.asarray(pseudo_data["triplet_indices"]).T


def evaluate_triplet_level(np, model, triplets: list[dict], args, *, encoded=None) -> dict:
    if encoded is None:
        pseudo_data = build_pseudo_retrieval_set(triplets, args.query_prompt, args.doc_prompt)
        encoded = encode_candidates(np, model, pseudo_data, args)
    query_emb, doc_emb, (q_ids, p_ids, n_ids) = encoded
    anchors = query_emb[q_ids]
    pos_scores = np.sum(anchors * doc_emb[p_ids], axis=-1)
    neg_scores = np.sum(anchors * doc_emb[n_ids], axis=-1)
    margins = pos_scores - neg_scores
    acc = (margins > 0).astype(np.float32)

    return {
        "num_triplets": len(triplets),
        "num_ties": int(np.count_nonzero(margins == 0)),
        "triplet_accuracy": round(float(acc.mean()), 6),
        "mean_margin": round(float(margins.mean()), 6),
        "std_margin": round(float(margins.std()), 6),
        "mean_pos_score": round(float(pos_scores.mean()), 6),
        "mean_neg_score": round(float(neg_scores.mean()), 6),
    }


def evaluate_pseudo_retrieval(np, model, pseudo_data: dict, model_name: str, output_dir, args, *, encoded=None) -> dict:
    id_to_doc = pseudo_data["id_to_doc"]
    queries = pseudo_data["queries"]
    if encoded is None:
        encoded = encode_candidates(np, model, pseudo_data, args)
    query_emb, doc_emb, _ = encoded

    topk_list = sorted(set(args.topk))
    summary = {"num_docs": len(id_to_doc), "num_queries": len(queries), "num_top1_tied_queries": 0}
    metric_sums = {f"{name}@{k}": 0.0 for k in topk_list for name in ("Recall", "MRR", "NDCG")}

    detail_path = output_dir / f"{model_name}_pseudo_retrieval_details.jsonl"
    max_k = max(2, max(topk_list), args.save_topk_details)
    with detail_path.open("x", encoding="utf-8") as details:
        for i, query in enumerate(queries):
            scores = np.dot(doc_emb, query_emb[i])
            ranked_docids = get_topk_indices(np, scores, max_k).tolist()
            if len(ranked_docids) > 1 and scores[ranked_docids[0]] == scores[ranked_docids[1]]:
                summary["num_top1_tied_queries"] += 1
            pos_docids = query["positive_docids"]

            for k in topk_list:
                metric_sums[f"Recall@{k}"] += recall_at_k(ranked_docids, pos_docids, k)
                metric_sums[f"MRR@{k}"] += mrr_at_k(ranked_docids, pos_docids, k)
                metric_sums[f"NDCG@{k}"] += ndcg_at_k(ranked_docids, pos_docids, k)

            row = {
                "query": query["raw_query"],
                "positive_docids": sorted(pos_docids),
                "topk": [
                    {
                        "rank": rank,
                        "docid": doc_id,
                        "score": float(scores[doc_id]),
                        "is_positive": doc_id in pos_docids,
                        "text": id_to_doc[doc_id],
                    }
                    for rank, doc_id in enumerate(ranked_docids[: args.save_topk_details], start=1)
                ],
            }
            details.write(json.dumps(row, ensure_ascii=False) + "\n")

    summary["metrics"] = {key: round(total / len(queries), 6) for key, total in metric_sums.items()}
    return summary


def evaluate_one_model(np, model_name: str, model_path: str, triplets: list[dict], pseudo_data: dict, output_dir: Path, args) -> dict:
    from .model import load_embedding_model

    print(f"[Load Model] {model_path}")
    model = load_embedding_model(model_path, device=args.device, max_seq_length=args.max_seq_length)

    encoded = encode_candidates(np, model, pseudo_data, args)
    triplet_result = evaluate_triplet_level(np, model, triplets, args, encoded=encoded)
    pseudo_result = evaluate_pseudo_retrieval(np, model, pseudo_data, model_name, output_dir, args, encoded=encoded)
    result = {
        "model_name": model_name,
        "model_path": model_path,
        "triplet_level": triplet_result,
        "pseudo_retrieval": pseudo_result,
    }
    write_json(output_dir / f"{model_name}_summary.json", result)
    print(f"\n[{model_name}] Summary")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def compare_metrics(base: dict, lora: dict, stage1: dict | None) -> dict:
    def metric_delta(candidate: dict, reference: dict) -> dict:
        return {
            key: round(float(candidate[key]) - float(value), 6)
            for key, value in reference.items()
            if isinstance(value, (int, float))
        }

    comparison = {"base": base, "lora": lora, "delta_lora_minus_base": metric_delta(lora, base)}
    if stage1 is not None:
        comparison["stage1"] = stage1
        comparison["delta_stage1_minus_base"] = metric_delta(stage1, base)
        comparison["delta_lora_minus_stage1"] = metric_delta(lora, stage1)
    return comparison


def compare_results(
    base_res: dict,
    lora_res: dict,
    output_dir: Path,
    *,
    stage1_res: dict | None = None,
    evaluation: dict | None = None,
) -> dict:
    compare = {
        "base_model_path": base_res["model_path"],
        "lora_model_path": lora_res["model_path"],
        "triplet_level": compare_metrics(
            base_res["triplet_level"],
            lora_res["triplet_level"],
            stage1_res["triplet_level"] if stage1_res is not None else None,
        ),
        "pseudo_retrieval": compare_metrics(
            base_res["pseudo_retrieval"]["metrics"],
            lora_res["pseudo_retrieval"]["metrics"],
            stage1_res["pseudo_retrieval"]["metrics"] if stage1_res is not None else None,
        ),
    }
    if stage1_res is not None:
        compare["stage1_model_path"] = stage1_res["model_path"]
    if evaluation is not None:
        compare["evaluation"] = evaluation

    write_json(output_dir / "compare_summary.json", compare)
    print("\n[Compare Summary]")
    print(json.dumps(compare, ensure_ascii=False, indent=2))
    return compare


def run_evaluate(args) -> int:
    import numpy as np
    import torch

    if args.max_seq_length <= 0 or args.batch_size <= 0:
        raise ValueError("--max-seq-length and --batch-size must be positive.")
    set_seed(args.seed)
    if args.device == "auto":
        args.device = "cuda:0" if torch.cuda.is_available() else "cpu"

    output_dir = project_path(args.output_dir)
    model_paths = {"base": args.base_model_path}
    if args.stage1_model_path:
        model_paths["stage1"] = args.stage1_model_path
    model_paths["lora"] = args.lora_model_path
    check_new_outputs(
        output_dir / "compare_summary.json",
        *(output_dir / f"{name}_summary.json" for name in model_paths),
        *(output_dir / f"{name}_pseudo_retrieval_details.jsonl" for name in model_paths),
    )

    triplet_path = project_path(args.test_triplet_path)
    triplets = load_triplets(triplet_path)
    pseudo_data = build_pseudo_retrieval_set(triplets, args.query_prompt, args.doc_prompt)
    with triplet_path.open("rb") as input_file:
        digest = hashlib.sha256()
        for chunk in iter(lambda: input_file.read(1024 * 1024), b""):
            digest.update(chunk)

    evaluation = {
        "test_triplet_path": args.test_triplet_path,
        "test_triplet_sha256": digest.hexdigest(),
        "num_triplets": len(triplets),
        "num_queries": len(pseudo_data["queries"]),
        "num_docs": len(pseudo_data["corpus_texts"]),
        "num_conflicting_triplets": pseudo_data["num_conflicting_triplets"],
        "query_prompt": args.query_prompt,
        "doc_prompt": args.doc_prompt,
        "max_seq_length": args.max_seq_length,
        "normalize_embeddings": args.normalize_embeddings,
        "topk": sorted(set(args.topk)),
        "batch_size": args.batch_size,
        "seed": args.seed,
        "device": args.device,
        "versions": {
            "numpy": np.__version__,
            "torch": torch.__version__,
            "sentence-transformers": version("sentence-transformers"),
            "transformers": version("transformers"),
        },
    }

    ensure_dir(output_dir)

    print(f"[Device] {args.device}")
    print(f"[Triplets] {len(triplets)}")
    print(f"[Pseudo Corpus] {len(pseudo_data['corpus_texts'])}")
    print(f"[Pseudo Queries] {len(pseudo_data['queries'])}")

    results = {
        name: evaluate_one_model(np, name, path, triplets, pseudo_data, output_dir, args)
        for name, path in model_paths.items()
    }
    compare_results(
        results["base"],
        results["lora"],
        output_dir,
        stage1_res=results.get("stage1"),
        evaluation=evaluation,
    )
    print(f"[DONE] Evaluation output: {output_dir}")
    return 0


def parse_topk(value: str) -> list[int]:
    try:
        cutoffs = [int(item) for item in value.split(",")]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected comma-separated positive integers") from exc
    if min(cutoffs) < 1:
        raise argparse.ArgumentTypeError("top-k values must be positive")
    return cutoffs


def parse_detail_count(value: str) -> int:
    count = int(value)
    if count < 0:
        raise argparse.ArgumentTypeError("detail count must be non-negative")
    return count


def add_subcommands(subparsers) -> None:
    parser = subparsers.add_parser("evaluate", help="Compare base and LoRA models on triplet and pseudo retrieval metrics.")
    parser.add_argument("--base-model-path", default=str(ASSETS_DIR / "models/kalm_embedding"))
    parser.add_argument("--lora-model-path", default=str(RUN_DIR / "stage2/final"), help="LoRA model (stage 2 when --stage1-model-path is supplied)")
    parser.add_argument("--stage1-model-path", help="Add the stage 1 LoRA model to the comparison")
    parser.add_argument("--test-triplet-path", default=str(SPLIT_DIR / "train_triplet_valid.jsonl"))
    parser.add_argument("--output-dir", default=str(RUN_DIR / "evaluation"))
    parser.add_argument("--query-prompt", type=normalize_prefix, default=QUERY_PROMPT)
    parser.add_argument("--doc-prompt", type=normalize_prefix, default="")
    parser.add_argument("--max-seq-length", type=int, default=256)
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--topk", type=parse_topk, default=[1, 5, 10], help="Positive cutoffs for pseudo retrieval, where Recall@K is the hit rate")
    parser.add_argument("--save-topk-details", type=parse_detail_count, default=10)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--device", default="auto")
    add_bool_arg(parser, "normalize_embeddings", True, "Normalize embeddings before scoring")
    parser.set_defaults(func=run_evaluate)
