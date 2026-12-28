from __future__ import annotations

import json

import numpy as np

from training.retrieval import mine
from training.retrieval.cli import main
from training.retrieval.common import read_jsonl, write_jsonl


def test_hard_gap_and_bm25_fallback(tmp_path, monkeypatch):
    train_path = tmp_path / "train.jsonl"
    extra_path = tmp_path / "extra.jsonl"
    hard_path = tmp_path / "hard.jsonl"
    mixed_path = tmp_path / "mixed.jsonl"
    stats_path = tmp_path / "stats.json"
    train_rows = [
        {"query": "query", "positive": "positive-b", "negative": "fallback-z"},
        {"query": "query", "positive": "positive-a", "negative": "fallback-a"},
        {"query": "query", "positive": "positive-a", "negative": "positive-b"},
    ]
    write_jsonl(train_path, [*train_rows, train_rows[0]])
    write_jsonl(extra_path, [{"text": text} for text in ("above", "boundary", "too-easy")])

    embeddings = {
        "query": 1.0,
        "positive-a": 1.0,
        "positive-b": 0.9375,
        "above": 1.125,
        "boundary": 0.875,
        "too-easy": 0.75,
        "fallback-a": 0.25,
        "fallback-z": 0.125,
    }

    class ToyModel:
        def encode(self, texts, **kwargs):
            return np.array([[embeddings[text]] for text in texts], dtype=np.float32)

    monkeypatch.setattr(mine, "load_embedding_model", lambda *args, **kwargs: ToyModel())
    assert main([
        "mine-hard-negatives",
        "--train-triplet-path", str(train_path),
        "--extra-corpus-path", str(extra_path),
        "--output-hard-path", str(hard_path),
        "--output-mixed-path", str(mixed_path),
        "--output-stats-path", str(stats_path),
        "--query-prompt", "",
        "--device", "cpu",
        "--max-hard-gap", "0.125",
        "--normalize-embeddings", "false",
    ]) == 0

    hard_rows = read_jsonl(hard_path)
    assert [(row["positive"], row["negative"], row["negative_source"]) for row in hard_rows] == [
        (positive, negative, source)
        for positive in ("positive-b", "positive-a")
        for negative, source in (
            ("boundary", "embedding_topk"),
            ("fallback-z", "bm25_fallback"),
            ("fallback-a", "bm25_fallback"),
        )
    ]
    assert hard_rows[0]["negative_score"] == 0.875
    assert hard_rows[1]["negative_score"] is None
    mixed_rows = read_jsonl(mixed_path)
    assert mixed_rows[:3] == train_rows
    assert len(mixed_rows) == 7
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert (stats["fallback_count"], stats["hard_rows"], stats["mixed_rows"]) == (2, 6, 7)
