"""Compare title-aware and fixed-window slicing on a single document."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from application.rag.core.errors import AppError
from application.rag.modules.ingest.chunking_service import chunk_text_by_title, extract_text_from_document
from application.rag.shared.text_chunker import simple_chunk_text

from .chunk_recall import Hit, bm25_search, faiss_search, fuse_rrf
from .client import http_json, model_ids, read_assistant_content, redact
from .common import (
    add_server_options,
    check_output_paths,
    non_negative_float,
    parse_server_args,
    positive_float,
    positive_int,
    run_path,
    write_report,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", required=True, type=Path)
    parser.add_argument("--query", required=True)
    parser.add_argument("--strategy", choices=("title", "simple", "both"), default="both")
    parser.add_argument("--chunk-size", type=positive_int, default=800)
    parser.add_argument("--overlap", type=int, default=100)
    parser.add_argument("--top-k", type=positive_int, default=3)
    parser.add_argument("--bm25-k1", type=positive_float, default=1.5)
    parser.add_argument("--bm25-b", type=non_negative_float, default=0.75)
    parser.add_argument("--hybrid", action="store_true", help="add RAG embeddings, FAISS and RRF to BM25")
    parser.add_argument("--rrf-k", type=positive_int, default=60)
    parser.add_argument("--save-index", action="store_true", help="archive FAISS indexes and all chunk texts")
    parser.add_argument("--rerank", action="store_true", help="rerank top hits with the RAG cross-encoder")
    parser.add_argument("--answers", action="store_true", help="send each strategy's hits to vLLM")
    parser.add_argument("--max-tokens", type=positive_int, default=512)
    parser.add_argument("--output", type=Path, help="default: runs/evaluation/<run>/chunking.json")
    add_server_options(parser, timeout=120)
    args = parse_server_args(parser, argv)
    args.output = args.output or run_path("evaluation", "chunking.json")
    if not args.query.strip():
        parser.error("--query must be non-empty")
    if not 0 <= args.overlap < args.chunk_size:
        parser.error("--overlap must be non-negative and smaller than --chunk-size")
    if args.bm25_b > 1:
        parser.error("--bm25-b must be between 0 and 1")
    if args.save_index and not args.hybrid:
        parser.error("--save-index requires --hybrid")
    return args


def answer_with_hits(args: argparse.Namespace, hits: list[Hit]) -> dict[str, Any]:
    from application.rag.modules.monitor.request_metrics import (
        build_usage_metrics, estimate_messages_tokens, estimate_text_tokens,
    )

    context = "\n\n".join(f"[Chunk {i}]\n{hit['content']}" for i, hit in enumerate(hits, 1))
    messages = [
        {"role": "system", "content": "只根据提供的片段简洁回答。信息不足时说明不知道，不要评价切片策略。"},
        {"role": "user", "content": f"检索片段：\n{context}\n\n问题：{args.query}"},
    ]
    data = http_json(args.base_url, "/v1/chat/completions", args.api_key, args.timeout, {
        "model": args.model, "temperature": args.temperature, "max_tokens": args.max_tokens,
        "messages": messages, "stream": False,
    })
    answer = read_assistant_content(data)
    return {
        "model": data.get("model") or args.model,
        "answer": answer,
        "finish_reason": data["choices"][0].get("finish_reason"),
        "prompt_tokens_est": estimate_messages_tokens(messages),
        "completion_tokens_est": estimate_text_tokens(answer),
        "usage": build_usage_metrics(data.get("usage"), messages=messages, answer_text=answer),
    }


def compare_strategies(args: argparse.Namespace) -> dict[str, Any]:
    check_output_paths(args.output)
    index_dir = args.output.with_name(args.output.stem + "_indexes")
    if args.save_index and index_dir.exists():
        raise ValueError(f"index directory already exists: {index_dir}")
    text = extract_text_from_document(str(args.file), args.file.name)
    if not text.strip():
        raise ValueError("the document contains no text")
    config: dict[str, Any] = {
        "filename": args.file.name, "text_chars": len(text), "query": args.query,
        "chunk_size": args.chunk_size, "overlap": args.overlap, "top_k": args.top_k,
        "bm25_k1": args.bm25_k1, "bm25_b": args.bm25_b,
    }
    if args.hybrid:
        from application.rag.modules.ingest import embedding_service as embedding

        query_vector = embedding.embed_query(args.query)
        config.update(
            embedding_provider=embedding.get_embedding_provider(),
            embedding_model=embedding.get_embedding_model_name(),
            normalize_embeddings=embedding.EMBEDDING_NORMALIZE, rrf_k=args.rrf_k,
        )
    if args.answers:
        if not args.model:
            models = model_ids(http_json(args.base_url, "/v1/models", args.api_key, args.timeout))
            if not models:
                raise ValueError("no served model found, specify --model")
            args.model = models[0]
        config.update(model=args.model, max_tokens=args.max_tokens, temperature=args.temperature)
    if args.save_index:
        index_dir.mkdir(parents=True, exist_ok=False)
        config["index_directory"] = index_dir.name

    results = {}
    for strategy in ("title", "simple") if args.strategy == "both" else (args.strategy,):
        if strategy == "title":
            chunks = chunk_text_by_title(text, args.file.name, args.chunk_size, args.overlap)
        else:
            chunks = simple_chunk_text(text, args.chunk_size, args.overlap)
        if not chunks:
            raise ValueError(f"{strategy} produced no chunks")
        hits = bm25_search(chunks, args.query, args.top_k, args.bm25_k1, args.bm25_b)
        result: dict[str, Any] = {"chunk_count": len(chunks), "bm25": hits}
        if args.hybrid:
            vectors = embedding.embed_documents(chunks)
            result["embedding_shape"] = list(vectors.shape)
            result["faiss"] = faiss_search(
                chunks, vectors, query_vector, args.top_k, index_dir / strategy if args.save_index else None,
            )
            hits = fuse_rrf(hits, result["faiss"], args.top_k, args.rrf_k)
            result["rrf"] = hits
        if args.rerank:
            from application.rag.modules.retrieval.reranker_service import rerank_hits

            hits, meta = rerank_hits(
                args.query, hits, args.top_k, recall_provider="hybrid_rrf" if args.hybrid else "bm25",
            )
            result["rerank"] = {"hits": hits, "meta": meta}
        if args.answers:
            result["completion"] = answer_with_hits(args, hits)
        results[strategy] = result
    return {"config": config, "strategies": results}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.hybrid or args.rerank:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("RERANK_LOCAL_FILES_ONLY", "true")
        os.environ.setdefault("RERANK_DOWNLOAD_IF_MISSING", "false")
    try:
        report = compare_strategies(args)
        write_report(report, args.output)
        for strategy, result in report["strategies"].items():
            print(f"{strategy}: {result['chunk_count']} chunks")
            for method in ("bm25", "faiss", "rrf"):
                if method in result:
                    print(f"  {method}: {[hit['chunk_index'] for hit in result[method]]}")
        print(f"JSON report: {args.output}")
        return int(args.rerank and any(
            row["rerank"]["hits"] and not row["rerank"]["meta"]["used"]
            for row in report["strategies"].values()
        ))
    except ImportError as exc:
        print(f"install evaluation/requirements-chunking.txt: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError, AppError) as exc:
        error = redact(str(exc), os.getenv("EMBEDDING_API_KEY"))
        print(f"error: {redact(error, args.api_key)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
