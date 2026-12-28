from __future__ import annotations

import pytest

from training.retrieval import visualize
from training.retrieval.cli import main
from training.retrieval.common import write_json, write_jsonl


def test_visualize_selects_matching_run_and_protects_results(tmp_path, monkeypatch):
    monkeypatch.setattr(visualize, "try_matplotlib", lambda: None)
    run_dir = tmp_path / "stage2"
    history = [{"step": 1, "loss": 0.2}, {"step": 2, "loss": 0.1}]
    write_json(run_dir / "checkpoint-2/trainer_state.json", {"log_history": history})
    write_jsonl(run_dir / "eval_history.jsonl", [
        {"global_step": 1, "metrics": {"eval_triplet_dev_cosine_accuracy": 0.8}},
        {"global_step": 2, "metrics": {"eval_triplet_dev_cosine_accuracy": 0.7}},
    ])
    comparison_file = tmp_path / "evaluation/compare_summary.json"
    write_json(comparison_file, {
        "base_model_path": "base",
        "lora_model_path": str(run_dir / "final"),
        "pseudo_retrieval": {"base": {"MRR@1": 0.1}, "lora": {"MRR@1": 0.2}},
    })
    assert visualize.load_compare_summary(run_dir, None) == comparison_file
    assert visualize.load_compare_summary(tmp_path / "stage1", None) is None
    out = tmp_path / "figures"
    args = ["visualize", "--run-dir", str(run_dir), "--output-dir", str(out)]
    assert main(args) == 0
    for image in ("loss_curve.png", "eval_accuracy.png", "compare_metrics.png"):
        assert (out / image).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert not (out / "gpu_memory.png").exists()
    summary = (out / "metrics_summary.md").read_text()
    assert "step `1`, value `0.800000`" in summary
    assert "Final logged loss: `0.100000`" in summary
    assert "| MRR@1 | 0.100000 | 0.200000 |" in summary
    with pytest.raises(FileExistsError):
        main(args)


def test_visualize_requires_source_data(tmp_path):
    with pytest.raises(FileNotFoundError):
        main(["visualize", "--run-dir", str(tmp_path / "nonexistent"),
              "--output-dir", str(tmp_path / "figures")])
    assert not (tmp_path / "figures").exists()
