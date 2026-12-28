from __future__ import annotations

import hashlib
import json

import pytest

from training.retrieval.cli import build_parser, main
from training.retrieval.common import encode_texts, get_topk_indices
from training.retrieval.evaluate import compare_results


def test_ranking_ties_follow_corpus_order():
    np = pytest.importorskip("numpy")
    scores = np.array([0.2, 0.4, 0.2, 0.5, 0.4, 0.4])
    for k in range(1, len(scores) + 2):
        assert get_topk_indices(np, scores, k).tolist() == [3, 1, 4, 5, 0, 2][:k]


def test_ties_and_conflicting_labels_are_reported(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    pytest.importorskip("torch")
    from training.retrieval import model

    class ConstantModel:
        def encode(self, texts, **kwargs):
            return [[1.0] for _ in texts]

    monkeypatch.setattr(model, "load_embedding_model", lambda *a, **kw: ConstantModel())
    rows = [
        {"query": "q", "positive": "p", "negative": "n"},
        {"query": " q ", "positive": "n", "negative": "other"},
    ]
    data = tmp_path / "input.jsonl"
    data.write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert main([
        "evaluate", "--test-triplet-path", str(data), "--output-dir", str(tmp_path),
        "--topk", "1", "--save-topk-details", "0", "--device", "cpu",
    ]) == 0
    comparison = json.loads((tmp_path / "compare_summary.json").read_text())
    assert comparison["evaluation"]["num_conflicting_triplets"] == 1
    summary = json.loads((tmp_path / "base_summary.json").read_text())
    assert summary["triplet_level"]["num_ties"] == 2
    assert summary["triplet_level"]["triplet_accuracy"] == 0.0
    assert summary["pseudo_retrieval"]["num_top1_tied_queries"] == 1
    assert summary["pseudo_retrieval"]["metrics"]["Recall@1"] == 1.0


@pytest.mark.parametrize("result", [[[float("nan")]], [[]], [[1], [1]], [1]])
def test_invalid_embeddings_are_rejected(result):
    np = pytest.importorskip("numpy")

    class Model:
        def encode(self, texts, **kwargs):
            return result

    with pytest.raises(ValueError):
        encode_texts(np, Model(), ["text"], 1, False)


@pytest.mark.parametrize(
    ("flag", "value"),
    [("--topk", ""), ("--topk", "1,,5"), ("--topk", "0"), ("--topk", "-1"), ("--save-topk-details", "-1")],
)
def test_evaluate_rejects_invalid_rank_arguments(flag, value):
    with pytest.raises(SystemExit) as error:
        build_parser().parse_args(["evaluate", flag, value])
    assert error.value.code == 2


def test_two_model_comparison_keeps_historical_fields(tmp_path):
    base = {
        "model_path": "base",
        "triplet_level": {"num_triplets": 2, "triplet_accuracy": 0.5},
        "pseudo_retrieval": {"metrics": {"Recall@1": 0.5}},
    }
    lora = {
        "model_path": "adapter",
        "triplet_level": {"num_triplets": 2, "triplet_accuracy": 1.0},
        "pseudo_retrieval": {"metrics": {"Recall@1": 1.0}},
    }

    comparison = compare_results(base, lora, tmp_path)

    assert comparison == {
        "base_model_path": "base",
        "lora_model_path": "adapter",
        "triplet_level": {
            "base": base["triplet_level"],
            "lora": lora["triplet_level"],
            "delta_lora_minus_base": {"num_triplets": 0.0, "triplet_accuracy": 0.5},
        },
        "pseudo_retrieval": {
            "base": base["pseudo_retrieval"]["metrics"],
            "lora": lora["pseudo_retrieval"]["metrics"],
            "delta_lora_minus_base": {"Recall@1": 0.5},
        },
    }
    assert json.loads((tmp_path / "compare_summary.json").read_text()) == comparison


def test_evaluate_compares_three_models_on_the_same_triplets(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    pytest.importorskip("torch")
    from training.retrieval import model

    triplet_path = tmp_path / "valid.jsonl"
    rows = [
        {"query": "query", "positive": "relevant", "negative": "irrelevant"},
        {"query": "query", "positive": "also relevant", "negative": "irrelevant"},
    ]
    data = "".join(json.dumps(row) + "\n" for row in rows).encode()
    triplet_path.write_bytes(data)
    output_dir = tmp_path / "evaluation"
    scores = {
        "base": {"relevant": 0.4, "also relevant": 0.1, "irrelevant": 0.5},
        "first": {"relevant": 0.4, "also relevant": 0.1, "irrelevant": 0.2},
        "second": {"relevant": 0.4, "also relevant": 0.3, "irrelevant": 0.1},
    }
    model_loads = []
    encoded = []

    class Model:
        def __init__(self, path):
            self.values = {"query": 1.0, **scores[path]}

        def encode(self, texts, **kwargs):
            assert not kwargs["normalize_embeddings"]
            encoded.extend(texts)
            return [[self.values[text]] for text in texts]

    def load_model(path, *, device, max_seq_length):
        model_loads.append((path, device, max_seq_length))
        return Model(path)

    monkeypatch.setattr(model, "load_embedding_model", load_model)
    arguments = [
        "evaluate",
        "--base-model-path", "base",
        "--stage1-model-path", "first",
        "--lora-model-path", "second",
        "--test-triplet-path", str(triplet_path),
        "--output-dir", str(output_dir),
        "--query-prompt", "",
        "--device", "cpu",
        "--normalize-embeddings", "false",
        "--topk", "5,1,1,2",
        "--save-topk-details", "2",
    ]
    assert main(arguments) == 0

    assert model_loads == [("base", "cpu", 256), ("first", "cpu", 256), ("second", "cpu", 256)]
    assert sorted(encoded) == sorted(["query", "relevant", "also relevant", "irrelevant"] * 3)
    comparison = json.loads((output_dir / "compare_summary.json").read_text())
    assert comparison["stage1_model_path"] == "first"
    assert comparison["evaluation"]["test_triplet_sha256"] == hashlib.sha256(data).hexdigest()
    assert comparison["evaluation"]["num_triplets"] == 2
    assert comparison["evaluation"]["num_queries"] == 1
    assert comparison["evaluation"]["num_docs"] == 3
    assert comparison["evaluation"]["topk"] == [1, 2, 5]
    triplets = comparison["triplet_level"]
    assert [triplets[name]["triplet_accuracy"] for name in ("base", "stage1", "lora")] == [0.0, 0.5, 1.0]
    assert triplets["delta_stage1_minus_base"]["triplet_accuracy"] == 0.5
    assert triplets["delta_lora_minus_base"]["triplet_accuracy"] == 1.0
    assert triplets["delta_lora_minus_stage1"]["triplet_accuracy"] == 0.5
    retrieval = comparison["pseudo_retrieval"]
    assert retrieval["stage1"]["Recall@1"] == 1.0
    assert retrieval["lora"]["NDCG@5"] == 1.0
    for name in ("base", "stage1", "lora"):
        assert (output_dir / f"{name}_summary.json").is_file()
        details = json.loads((output_dir / f"{name}_pseudo_retrieval_details.jsonl").read_text())
        assert details["positive_docids"] == [0, 2]
        assert len(details["topk"]) == 2
    before = (output_dir / "base_pseudo_retrieval_details.jsonl").read_bytes()
    with pytest.raises(FileExistsError):
        main(arguments)
    assert len(model_loads) == 3
    assert (output_dir / "base_pseudo_retrieval_details.jsonl").read_bytes() == before
