from __future__ import annotations

import json
from pathlib import Path

import pytest

from training.retrieval.cli import build_parser, main
from training.retrieval.common import project_path, read_jsonl, write_jsonl
from project_paths import ASSETS_DIR, PROJECT_ROOT


def test_retrieval_defaults_separate_assets_and_run_outputs(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    parser = build_parser()
    clean = parser.parse_args(["clean-data"])
    assert project_path(clean.input_dir) == ASSETS_DIR / "datasets/dureader_retrieval"
    train = parser.parse_args(["train"])
    mine = parser.parse_args(["mine-hard-negatives"])
    evaluate = parser.parse_args(["evaluate"])
    visualize = parser.parse_args(["visualize"])
    assert train.train_path == mine.output_mixed_path
    assert train.valid_path == evaluate.test_triplet_path
    assert Path(evaluate.lora_model_path) == Path(train.output_dir) / "final"
    assert visualize.run_dir == train.output_dir
    for output in (clean.output_dir, train.output_dir, mine.output_hard_path,
                   evaluate.output_dir, visualize.output_dir):
        assert project_path(output).is_relative_to(PROJECT_ROOT / "runs/retrieval")


def test_clean_bm25_and_split_by_unique_query(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    clean = tmp_path / "clean"
    (raw / "passage_collection.tsv").write_text(
        "1\talpha beta one\n2\talpha beta two\n3\talpha beta three\n"
        "3\tduplicate id\n4\tx\nbad row\n", encoding="utf-8",
    )
    (raw / "queries.train.tsv").write_text("1\talpha\n2\tbeta\n", encoding="utf-8")
    assert main(["clean-data", "--input-dir", str(raw), "--output-dir", str(clean)]) == 0
    report = (clean / "data_report.txt").read_text(encoding="utf-8")
    for stat in ("duplicate_id: 1", "too_short: 1", "bad_column_count: 1", "written_rows: 3"):
        assert stat in report

    corpus = clean / "corpus.clean.tsv"
    converted = clean / "corpus.jsonl"
    assert main(["to-pyserini-jsonl", "--input-tsv", str(corpus), "--output-jsonl", str(converted)]) == 0
    assert read_jsonl(converted) == [
        {"id": str(i), "contents": f"alpha beta {word}"}
        for i, word in enumerate(("one", "two", "three"), 1)
    ]
    full = clean / "triplets.jsonl"
    assert main([
        "build-triplets", "--backend", "python-bm25",
        "--corpus-file", str(corpus), "--query-file", str(clean / "query.train.clean.tsv"),
        "--output-triplet", str(full), "--output-preview", str(clean / "preview.jsonl"),
        "--output-report", str(clean / "bm25.txt"), "--negatives-per-query", "2",
        "--negative-rank-start", "2", "--negative-rank-end", "3",
    ]) == 0
    assert len(read_jsonl(full)) == 4
    assert main(["inspect-triplets", "--input-triplet", str(full), "--output-dir", str(clean)]) == 0
    assert len(read_jsonl(clean / "triplet_inspection_samples.jsonl")) == 4
    assert main(["split-triplets", "--input-triplet", str(full), "--output-dir", str(clean)]) == 0
    train = read_jsonl(clean / "train_triplet_train.jsonl")
    valid = read_jsonl(clean / "train_triplet_valid.jsonl")
    assert len(train) == len(valid) == 2
    assert {row["query"] for row in train}.isdisjoint(row["query"] for row in valid)


def test_no_overwrite_on_colliding_output(tmp_path):
    original = tmp_path / "input.jsonl"
    rows = [{"query": q, "positive": "a", "negative": "b"} for q in ("x", "y")]
    write_jsonl(original, rows)
    with pytest.raises(FileExistsError):
        main(["split-triplets", "--input-triplet", str(original), "--output-dir", str(tmp_path),
              "--output-valid-file", original.name])
    assert read_jsonl(original) == rows
    assert not (tmp_path / "train_triplet_train.jsonl").exists()


def test_split_rejects_single_normalized_query(tmp_path):
    source = tmp_path / "input.jsonl"
    write_jsonl(source, [
        {"query": "q a", "positive": "p", "negative": "n"},
        {"query": " q  a", "positive": "p", "negative": "n2"},
    ])
    with pytest.raises(ValueError, match="queries"):
        main(["split-triplets", "--input-triplet", str(source), "--output-dir", str(tmp_path)])


def test_bad_input_and_invalid_split_are_explicit(tmp_path):
    with pytest.raises(FileNotFoundError):
        main(["clean-data", "--input-dir", str(tmp_path), "--output-dir", str(tmp_path)])
    source = tmp_path / "input.jsonl"
    source.write_text(json.dumps({"query": "q", "positive": "p", "negative": "n"}))
    for ratio in ("1", "-0.2", "0", "nan"):
        with pytest.raises(ValueError, match="valid-ratio"):
            main(["split-triplets", "--input-triplet", str(source),
                  "--output-dir", str(tmp_path), "--valid-ratio", ratio])
