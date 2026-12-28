import json
import shutil

import pytest

from training.retrieval.cli import build_parser, main
from training.retrieval.train import TrainConfig, cfg_from_args


def test_training_defaults_match_config():
    parser = build_parser()
    assert cfg_from_args(parser.parse_args(["train"])) == TrainConfig()
    config = cfg_from_args(parser.parse_args(["train", "--bf16", "true"]))
    assert config.bf16 and not config.fp16


@pytest.mark.parametrize("flags", [
    ["--fp16", "true", "--bf16", "true"],
    ["--per-device-train-batch-size", "0"],
    ["--eval-steps", "0"],
    ["--triplet-margin", "-0.1"],
    ["--learning-rate", "nan"],
    ["--use-matryoshka", "true", "--matryoshka-dims", "512,256"],
])
def test_invalid_training_config(flags):
    with pytest.raises(ValueError):
        cfg_from_args(build_parser().parse_args(["train", *flags]))


def test_training_saves_reloadable_adapters(tmp_path, monkeypatch, caplog):
    pytest.importorskip("numpy")
    torch = pytest.importorskip("torch")
    pytest.importorskip("peft")
    pytest.importorskip("datasets")
    pytest.importorskip("accelerate")
    sentence_transformers = pytest.importorskip("sentence_transformers", minversion="5.6")
    from safetensors.torch import load_file
    from sentence_transformers.sentence_transformer.modules import Pooling, Transformer
    from transformers import BertConfig, BertModel, BertTokenizerFast
    from training.retrieval import model as loader

    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)

    model_dir = tmp_path / "bert"
    model_dir.mkdir()
    vocab = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]", "one", "two", "three", "four", "five", "six"]
    vocab_file = model_dir / "vocab.txt"
    vocab_file.write_text("\n".join(vocab), encoding="utf-8")
    BertTokenizerFast(vocab_file=str(vocab_file)).save_pretrained(model_dir)
    BertModel(
        BertConfig(
            vocab_size=len(vocab),
            hidden_size=16,
            num_hidden_layers=1,
            num_attention_heads=2,
            intermediate_size=24,
        )
    ).save_pretrained(model_dir)

    base_dir = tmp_path / "base"
    encoder = Transformer(str(model_dir))
    pooling = Pooling(16)
    sentence_transformers.SentenceTransformer(modules=[encoder, pooling], device="cpu").save_pretrained(base_dir)

    train_path = tmp_path / "train.jsonl"
    triplets = [
        {"query": "one", "positive": "two", "negative": "three"},
        {"query": "one", "positive": "two", "negative": "six"},
    ]
    train_path.write_text("".join(json.dumps(row) + "\n" for row in triplets), encoding="utf-8")
    pair_path = tmp_path / "pairs.jsonl"
    pairs = [{"query": "one", "positive": "two"}, {"query": "four", "positive": "five"}]
    pair_path.write_text("".join(json.dumps(row) + "\n" for row in pairs), encoding="utf-8")
    stage1 = tmp_path / "stage1"
    stage2 = tmp_path / "stage2"
    train_args = [
        "train",
        "--train-path", str(train_path),
        "--valid-path", str(train_path),
        "--per-device-train-batch-size", "2",
        "--grad-acc-steps", "1",
        "--dataloader-num-workers", "0",
        "--max-seq-length", "16",
        "--lora-r", "2",
        "--lora-alpha", "4",
        "--warmup-ratio", "0",
        "--learning-rate", "0.001",
        "--triplet-margin", "2",
        "--eval-steps", "1",
        "--save-steps", "1",
        "--logging-steps", "1",
    ]

    num_threads = torch.get_num_threads()
    torch.set_num_threads(1)
    try:
        assert main([*train_args, "--model-name", str(base_dir), "--output-dir", str(stage1)]) == 0
        best = json.loads((stage1 / "best_metric_summary.json").read_text(encoding="utf-8"))
        assert best["best_model_checkpoint"] == str(stage1 / "checkpoint-1")
        assert best["best_metric_value"] is not None
        assert "Could not load the best model" not in caplog.text
        config = json.loads((stage1 / "train_config.json").read_text(encoding="utf-8"))
        assert config["fp16"] is False
        assert json.loads((stage1 / "trainer_state.json").read_text())["global_step"] == 1
        with pytest.raises(RuntimeError, match="No optimizer steps"):
            main([
                *train_args, "--model-name", str(base_dir), "--output-dir", str(tmp_path / "empty"),
                "--loss-type", "cached_mnrl",
            ])
        assert not (tmp_path / "empty" / "final").exists()

        for checkpoint in (stage1 / "checkpoint-1", stage1 / "final"):
            assert (checkpoint / "config.json").is_file()
            assert (checkpoint / "adapter_model.safetensors").is_file()
            assert not (checkpoint / "model.safetensors").exists()

        adapter_dir = tmp_path / "adapter"
        shutil.copytree(stage1 / "final", adapter_dir)
        (adapter_dir / "config.json").unlink()
        assert main([
            *train_args,
            "--train-path", str(pair_path),
            "--model-name", str(adapter_dir),
            "--output-dir", str(stage2),
            "--loss-type", "cached_mnrl",
            "--save-strategy", "no",
        ]) == 0
        best = json.loads((stage2 / "best_metric_summary.json").read_text(encoding="utf-8"))
        assert best["best_model_checkpoint"] is None
        assert best["best_metric_value"] is not None

        best_weights = load_file(stage1 / "checkpoint-1" / "adapter_model.safetensors")
        stage1_weights = load_file(stage1 / "final" / "adapter_model.safetensors")
        stage2_weights = load_file(stage2 / "final" / "adapter_model.safetensors")
        assert any(weight.count_nonzero() for name, weight in stage1_weights.items() if "lora_B" in name)
        assert best_weights.keys() == stage1_weights.keys() == stage2_weights.keys()
        assert all(torch.equal(weight, best_weights[name]) for name, weight in stage1_weights.items())
        assert any(not torch.equal(weight, stage2_weights[name]) for name, weight in stage1_weights.items())

        relocated = tmp_path / "relocated"
        (relocated / "models").mkdir(parents=True)
        (relocated / "models/kalm_embedding").symlink_to(base_dir, target_is_directory=True)
        monkeypatch.setattr(loader, "ASSETS_DIR", relocated)
        config_path = adapter_dir / "adapter_config.json"
        adapter = json.loads(config_path.read_text())
        adapter["base_model_name_or_path"] = str(tmp_path / "original/models/kalm_embedding")
        config_path.write_text(json.dumps(adapter))
        reloaded = loader.load_embedding_model(str(adapter_dir), device="cpu", max_seq_length=16)
        assert reloaded.max_seq_length == 16
        expected = loader.load_embedding_model(str(stage1 / "final"), device="cpu", max_seq_length=16)
        assert torch.allclose(reloaded.encode(["one"], convert_to_tensor=True),
                              expected.encode(["one"], convert_to_tensor=True))
        assert json.loads(config_path.read_text()) == adapter

        with pytest.raises(FileExistsError, match="not empty"):
            main([*train_args, "--model-name", str(base_dir), "--output-dir", str(stage1)])
    finally:
        torch.set_num_threads(num_threads)
