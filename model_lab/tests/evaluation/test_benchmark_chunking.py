"""Offline recall and explicit opt-in for external generation."""

import json
import math
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from evaluation import benchmark_chunking as bench
from evaluation.chunk_recall import bm25_search, faiss_search, fuse_rrf, tokenize
from project_paths import PROJECT_ROOT


@pytest.fixture
def document(tmp_path):
    path = tmp_path / "sample.md"
    path.write_text("# Alpha\nOwnership and pointers.\n\n# Beta\nLoops and vectors.\n", encoding="utf-8")
    return path


def test_bm25_counts_chinese_bigrams_and_repeated_terms():
    assert tokenize("中文 输入API") == ["中", "文", "中文", "输", "入", "输入", "api"]
    hits = bm25_search(["alpha", "beta"], "Alpha Alpha", 3)
    assert len(hits) == 1
    assert hits[0]["chunk_index"] == 0
    assert hits[0]["score"] == pytest.approx(2 * math.log(2))
    assert not bm25_search(["alpha"], "missing", 1)


def test_rrf_uses_ranks_and_no_duplicate_votes():
    a = {"chunk_index": 0, "content": "a", "score": 0.6}
    b = {"chunk_index": 1, "content": "b", "score": 0.3}
    result = fuse_rrf([a, b], [b, b], 2)
    assert [hit["chunk_index"] for hit in result] == [1, 0]
    assert result[0]["score"] == pytest.approx(1 / 61 + 1 / 62)
    assert result[0]["bm25_rank"] == 2 and result[0]["faiss_rank"] == 1
    assert a["score"] == 0.6 and b["score"] == 0.3


def test_default_bm25_run_requires_no_third_party_packages(document, tmp_path):
    path = tmp_path / "benchmark.json"
    args = [
        sys.executable, "-S", "-m", "evaluation.benchmark_chunking", "--file", str(document),
        "--query", "ownership", "--output", str(path),
    ]
    subprocess.run(args, cwd=PROJECT_ROOT, capture_output=True, check=True, timeout=10)
    report = json.loads(path.read_text())
    assert report["strategies"]["title"]["chunk_count"] == 2
    assert report["strategies"]["simple"]["chunk_count"] == 1
    for result in report["strategies"].values():
        assert result["bm25"][0]["chunk_index"] == 0
        assert "faiss" not in result and "completion" not in result
    assert bench.main(args[4:]) == 2
    assert json.loads(path.read_text()) == report


@pytest.mark.parametrize("options", [
    ["--chunk-size", "10", "--overlap", "10"], ["--save-index"], ["--bm25-b", "1.1"],
])
def test_invalid_args_rejected_before_loading_document(options):
    with pytest.raises(SystemExit):
        bench.parse_args(["--file", "missing.md", "--query", "x", *options])


def test_faiss_checks_dimension_and_finiteness():
    pytest.importorskip("faiss")
    with pytest.raises(ValueError, match="dimensions"):
        faiss_search(["a"], [[1, 2]], [1], 2)
    with pytest.raises(ValueError, match="finite"):
        faiss_search(["a"], [[1, math.nan]], [0, 1], 2)


def test_hybrid_and_answers_with_real_faiss_and_loopback_servers(document, tmp_path):
    faiss = pytest.importorskip("faiss")
    pytest.importorskip("torch")
    pytest.importorskip("pymysql")
    pytest.importorskip("dotenv")
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers.get("Authorization"), data))
            if self.path == "/v1/embeddings":
                result = {"data": [
                    {"index": i, "embedding": [1, 0] if "ownership" in text.lower() else [0, 1]}
                    for i, text in enumerate(data["input"])
                ]}
            elif self.path == "/v1/chat/completions":
                result = {
                    "choices": [{"message": {"content": "example"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 2},
                }
            else:
                return self.send_error(404)
            raw = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    path = tmp_path / "benchmark.json"
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        root = f"http://127.0.0.1:{httpd.server_port}"
        worker = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            result = subprocess.run(
                [sys.executable, "-m", "evaluation.benchmark_chunking", "--file", str(document),
                 "--query", "ownership", "--hybrid", "--save-index", "--answers", "--output", str(path)],
                cwd=PROJECT_ROOT, env={
                    **os.environ, "HF_HUB_OFFLINE": "1", "CUDA_VISIBLE_DEVICES": "",
                    "EMBEDDING_PROVIDER": "openai_compatible", "EMBEDDING_MODEL": "fixture-embed",
                    "EMBEDDING_API_KEY": "fixture-embed-key", "EMBEDDING_BASE_URL": root + "/v1",
                    "VLLM_BASE_URL": root, "VLLM_SERVED_MODEL_NAME": "fixture-chat",
                    "VLLM_API_KEY": "fixture-chat-key",
                }, capture_output=True, text=True, check=True, timeout=45,
            )
        finally:
            httpd.shutdown()
            worker.join()
    raw = path.read_text()
    for secret in ("fixture-embed-key", "fixture-chat-key"):
        assert secret not in raw + result.stdout + result.stderr
    assert len(calls) == 5
    for endpoint, auth, data in calls:
        if endpoint == "/v1/embeddings":
            assert auth == "Bearer fixture-embed-key"
        else:
            assert auth == "Bearer fixture-chat-key"
            assert "Ownership and pointers" in data["messages"][1]["content"]

    report = json.loads(raw)
    for name, row in report["strategies"].items():
        assert row["rrf"][0]["chunk_index"] == 0
        assert row["faiss"][0]["score"] == 1
        assert row["completion"]["usage"]["total_tokens"] == 9
        prefix = tmp_path / report["config"]["index_directory"] / name
        index = faiss.read_index(str(prefix.with_suffix(".faiss")))
        chunks = json.loads(prefix.with_suffix(".json").read_text())
        assert index.ntotal == row["chunk_count"] == len(chunks)


def test_requested_rerank_fallback_is_not_reported_as_reranked(document, tmp_path, monkeypatch):
    pytest.importorskip("torch")
    from application.rag.modules.retrieval import reranker_service

    monkeypatch.setattr(reranker_service, "RERANK_ENABLE", False)
    for key in ("HF_HUB_OFFLINE", "RERANK_LOCAL_FILES_ONLY", "RERANK_DOWNLOAD_IF_MISSING"):
        monkeypatch.setenv(key, "1" if key != "RERANK_DOWNLOAD_IF_MISSING" else "0")
    path = tmp_path / "result.json"
    assert bench.main([
        "--file", str(document), "--query", "ownership", "--rerank", "--output", str(path),
    ]) == 1
    result = json.loads(path.read_text())["strategies"]["title"]
    assert not result["rerank"]["meta"]["used"]
