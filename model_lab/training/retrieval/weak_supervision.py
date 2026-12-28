from __future__ import annotations

import json
import math
import random
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path

from .common import DATA_DIR, check_new_outputs, ensure_dir, iter_tsv_2col, normalize_text, project_path


TOKEN_PATTERN = re.compile(r"[\u4e00-\u9fff]|[a-zA-Z0-9]+")


def tokenize(text: str) -> list[str]:
    return TOKEN_PATTERN.findall(normalize_text(text).lower())


class BM25Retriever:
    def __init__(self, corpus_items: Iterable[tuple[str, str]], k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self.doc_ids: list[str] = []
        self.doc_texts: list[str] = []
        self.doc_lens: list[int] = []
        self.df: defaultdict[str, int] = defaultdict(int)
        self.idf: dict[str, float] = {}
        self.inverted_index: defaultdict[str, list[tuple[int, int]]] = defaultdict(list)

        for docid, text in corpus_items:
            tokens = tokenize(text)
            if not tokens:
                continue
            tf = Counter(tokens)
            doc_idx = len(self.doc_ids)
            self.doc_ids.append(docid)
            self.doc_texts.append(text)
            self.doc_lens.append(len(tokens))
            for token, freq in tf.items():
                self.df[token] += 1
                self.inverted_index[token].append((doc_idx, freq))

        self.n_docs = len(self.doc_ids)
        self.avgdl = sum(self.doc_lens) / self.n_docs if self.n_docs else 0.0
        for token, df in self.df.items():
            self.idf[token] = math.log(1 + (self.n_docs - df + 0.5) / (df + 0.5))

    def retrieve(self, query_text: str, top_k: int) -> list[dict]:
        query_tokens = dict.fromkeys(tokenize(query_text))
        scores: defaultdict[int, float] = defaultdict(float)
        if not query_tokens or not self.avgdl:
            return []

        for token in query_tokens:
            idf = self.idf.get(token)
            if idf is None:
                continue
            for doc_idx, tf in self.inverted_index[token]:
                dl = self.doc_lens[doc_idx]
                denom = tf + self.k1 * (1 - self.b + self.b * dl / self.avgdl)
                scores[doc_idx] += idf * (tf * (self.k1 + 1)) / denom

        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:top_k]
        return [
            {
                "docid": self.doc_ids[doc_idx],
                "text": self.doc_texts[doc_idx],
                "score": float(score),
            }
            for doc_idx, score in ranked
        ]


def write_report(path: Path, title: str, config: dict, stats: Counter) -> None:
    ensure_dir(path.parent)
    with open(path, "x", encoding="utf-8") as f:
        f.write(title + "\n")
        f.write("=" * 60 + "\n\n")
        f.write("CONFIG\n")
        for key, value in config.items():
            f.write(f"{key}: {value}\n")
        f.write("\nSTATS\n")
        for key, value in stats.items():
            f.write(f"{key}: {value}\n")


def choose_negatives(
    results: list[dict],
    positive: dict,
    neg_start_rank: int,
    neg_end_rank: int,
    min_doc_len: int,
) -> list[dict]:
    start = neg_start_rank - 1
    end = min(neg_end_rank, len(results)) - 1
    if start > end:
        return []

    candidates: list[dict] = []
    for item in results[start : end + 1]:
        if item["docid"] == positive["docid"]:
            continue
        if len(item["text"]) < min_doc_len:
            continue
        if item["text"] == positive["text"]:
            continue
        candidates.append(item)
    return candidates


def write_triplets_from_results(
    query_items: Iterable[tuple[str, str]],
    retrieve,
    args,
    output_triplet: Path,
    output_preview: Path,
) -> Counter:
    rng = random.Random(args.seed)
    stats: Counter = Counter()
    ensure_dir(output_triplet.parent)
    ensure_dir(output_preview.parent)

    with open(output_triplet, "x", encoding="utf-8") as f_triplet, open(
        output_preview, "x", encoding="utf-8"
    ) as f_preview:
        for q_idx, (qid, query) in enumerate(query_items):
            if args.max_queries is not None and q_idx >= args.max_queries:
                break

            stats["total_queries"] += 1
            query = normalize_text(query)
            if len(query) < args.min_query_len:
                stats["skip_short_query"] += 1
                continue

            results = retrieve(query, args.top_k)
            if not results:
                stats["skip_no_result"] += 1
                continue

            preview_obj = {
                "qid": qid,
                "query": query,
                "topk": [
                    {
                        "rank": rank + 1,
                        "docid": item["docid"],
                        "score": item["score"],
                        "text": item["text"],
                    }
                    for rank, item in enumerate(results[: args.preview_top_k])
                ],
            }
            f_preview.write(json.dumps(preview_obj, ensure_ascii=False) + "\n")
            stats["preview_written"] += 1

            if len(results) < max(args.negative_rank_start, 2):
                stats["skip_not_enough_results"] += 1
                continue

            positive = results[0]
            if len(positive["text"]) < args.min_doc_len:
                stats["skip_positive_too_short"] += 1
                continue
            if args.min_top1_score is not None and positive["score"] < args.min_top1_score:
                stats["skip_low_top1_score"] += 1
                continue
            if args.min_score_margin is not None and len(results) >= 2:
                if positive["score"] - results[1]["score"] < args.min_score_margin:
                    stats["skip_small_margin"] += 1
                    continue

            candidates = choose_negatives(
                results,
                positive=positive,
                neg_start_rank=args.negative_rank_start,
                neg_end_rank=args.negative_rank_end,
                min_doc_len=args.min_doc_len,
            )
            if not candidates:
                stats["skip_no_valid_negative"] += 1
                continue

            for neg in rng.sample(candidates, min(args.negatives_per_query, len(candidates))):
                f_triplet.write(
                    json.dumps(
                        {
                            "qid": qid,
                            "query": query,
                            "positive_docid": positive["docid"],
                            "positive_score": positive["score"],
                            "positive": positive["text"],
                            "negative_docid": neg["docid"],
                            "negative_score": neg["score"],
                            "negative": neg["text"],
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                stats["triplets_written"] += 1

            stats["queries_used"] += 1
            if args.progress_every and stats["total_queries"] % args.progress_every == 0:
                print(f"[INFO] processed {stats['total_queries']} queries")

    return stats


def safe_raw_to_text(raw_json_str: str) -> str:
    try:
        obj = json.loads(raw_json_str)
    except (json.JSONDecodeError, TypeError):
        return ""
    return normalize_text(obj.get("contents")) if isinstance(obj, dict) else ""


def run_pyserini(args) -> Counter:
    from pyserini.search.lucene import LuceneSearcher

    index_dir = project_path(args.index_dir)
    query_file = project_path(args.query_file)

    searcher = LuceneSearcher(str(index_dir))
    searcher.set_bm25(args.bm25_k1, args.bm25_b)
    query_items = iter_tsv_2col(query_file, min_text_len=args.min_query_len)

    def retrieve(query: str, top_k: int) -> list[dict]:
        results = []
        for hit in searcher.search(query, k=top_k):
            doc = searcher.doc(hit.docid)
            text = safe_raw_to_text(doc.raw()) if doc is not None else ""
            if text:
                results.append({"docid": hit.docid, "score": float(hit.score), "text": text})
        return results

    return write_triplets_from_results(
        query_items=query_items,
        retrieve=retrieve,
        args=args,
        output_triplet=project_path(args.output_triplet),
        output_preview=project_path(args.output_preview),
    )


def run_python_bm25(args) -> Counter:
    corpus_file = project_path(args.corpus_file)
    query_file = project_path(args.query_file)

    print(f"[INFO] Loading corpus: {corpus_file}")
    corpus_items = iter_tsv_2col(corpus_file, min_text_len=args.min_doc_len)
    query_items = iter_tsv_2col(query_file, min_text_len=args.min_query_len)

    print("[INFO] Building in-memory BM25 index")
    retriever = BM25Retriever(corpus_items, k1=args.bm25_k1, b=args.bm25_b)
    print(f"[INFO] Indexed docs: {retriever.n_docs}, avgdl: {retriever.avgdl:.4f}")

    return write_triplets_from_results(
        query_items=query_items,
        retrieve=retriever.retrieve,
        args=args,
        output_triplet=project_path(args.output_triplet),
        output_preview=project_path(args.output_preview),
    )


def run_build_triplets(args) -> int:
    if not 1 <= args.negative_rank_start <= min(args.top_k, args.negative_rank_end) or args.top_k < 2:
        raise ValueError("Negative rank range must overlap the positive top-k range.")
    if args.negatives_per_query <= 0:
        raise ValueError("--negatives-per-query must be positive.")
    if args.max_queries is not None and args.max_queries <= 0:
        raise ValueError("--max-queries must be positive.")
    if not (0 <= args.bm25_b <= 1 and math.isfinite(args.bm25_k1) and args.bm25_k1 >= 0):
        raise ValueError("BM25 requires 0 <= b <= 1 and a non-negative finite k1.")
    query_file = project_path(args.query_file)
    if not query_file.is_file():
        raise FileNotFoundError(query_file)
    report_path = project_path(args.output_report)
    check_new_outputs(project_path(args.output_triplet), project_path(args.output_preview), report_path)
    if args.backend == "pyserini":
        stats = run_pyserini(args)
    else:
        stats = run_python_bm25(args)

    write_report(
        report_path,
        title=f"{args.backend} BM25 Weak Supervision Report",
        config={
            "backend": args.backend,
            "query_file": project_path(args.query_file),
            "corpus_file": project_path(args.corpus_file),
            "index_dir": project_path(args.index_dir),
            "top_k": args.top_k,
            "preview_top_k": args.preview_top_k,
            "negative_rank_start": args.negative_rank_start,
            "negative_rank_end": args.negative_rank_end,
            "negatives_per_query": args.negatives_per_query,
            "max_queries": args.max_queries,
            "bm25_k1": args.bm25_k1,
            "bm25_b": args.bm25_b,
            "seed": args.seed,
            "min_query_len": args.min_query_len,
            "min_doc_len": args.min_doc_len,
            "min_top1_score": args.min_top1_score,
            "min_score_margin": args.min_score_margin,
        },
        stats=stats,
    )

    if not stats["triplets_written"]:
        raise ValueError(f"No usable triplets. Review candidate ranks and filters in {report_path}")
    print("[DONE] Weak supervision triplets built")
    print(f"[DONE] Triplet: {project_path(args.output_triplet)}")
    print(f"[DONE] Preview: {project_path(args.output_preview)}")
    print(f"[DONE] Report: {report_path}")
    return 0


def add_subcommands(subparsers) -> None:
    parser = subparsers.add_parser("build-triplets", help="Build weak-supervision triplets with BM25.")
    parser.add_argument("--backend", choices=["pyserini", "python-bm25"], default="pyserini")
    parser.add_argument("--index-dir", default=str(DATA_DIR / "pyserini_index"))
    parser.add_argument("--corpus-file", default=str(DATA_DIR / "corpus.clean.tsv"))
    parser.add_argument("--query-file", default=str(DATA_DIR / "query.train.clean.tsv"))
    parser.add_argument("--output-triplet", default=str(DATA_DIR / "train_triplet.jsonl"))
    parser.add_argument("--output-preview", default=str(DATA_DIR / "bm25_preview.jsonl"))
    parser.add_argument("--output-report", default=str(DATA_DIR / "triplet_report.txt"))
    parser.add_argument("--top-k", type=int, default=50)
    parser.add_argument("--preview-top-k", type=int, default=10)
    parser.add_argument("--negative-rank-start", type=int, default=10)
    parser.add_argument("--negative-rank-end", type=int, default=30)
    parser.add_argument("--negatives-per-query", type=int, default=1)
    parser.add_argument("--min-query-len", type=int, default=2)
    parser.add_argument("--min-doc-len", type=int, default=5)
    parser.add_argument("--min-top1-score", type=float, default=None)
    parser.add_argument("--min-score-margin", type=float, default=None)
    parser.add_argument("--max-queries", type=int, default=None)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--bm25-k1", type=float, default=0.9)
    parser.add_argument("--bm25-b", type=float, default=0.4)
    parser.add_argument("--progress-every", type=int, default=1000)
    parser.set_defaults(func=run_build_triplets)
