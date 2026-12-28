import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
import torch
from fastapi.testclient import TestClient

from training.intent_router import DEFAULT_MODEL, MODEL_ID, data, download, evaluate
from training.intent_router.core import MAX_INPUT_TOKENS, PROMPT_HASH, Router, parse_route
from training.intent_router.data import LabelCollator, load_rows, load_splits, split_rows, training_example
from training.intent_router.evaluate import summarize, summarize_quality
from training.intent_router.serve import create_app


class Tokenizer:
    eos_token_id = 99

    def apply_chat_template(self, messages, tokenize, add_generation_prompt, return_dict):
        assert return_dict is False
        prefix = [1, 2, 3, 4]
        return prefix if add_generation_prompt else prefix + [10, 99, 7]

    def decode(self, ids, skip_special_tokens):
        return "small"


def write_rows(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    return path


@pytest.mark.parametrize("output,expected", [("small", "small"), (" large\n", "large"), ("small because", None), ("SMALL", None), ("", None), ('{"route":"small"}', None)])
def test_parse_route(output, expected):
    assert parse_route(output) == expected


def test_data_deduplication_and_conflicting_labels(tmp_path):
    path = write_rows(tmp_path / "data.jsonl", [{"text": " a ", "route": "small"}, {"text": "a", "route": "small"}])
    assert load_rows(path) == [{"text": "a", "route": "small"}]
    write_rows(path, [{"text": "a", "route": "small"}, {"text": "a", "route": "large"}])
    with pytest.raises(ValueError, match="Conflicting"):
        load_rows(path)


@pytest.mark.parametrize("row", [{"text": " ", "route": "small"}, {"text": 3, "route": "large"}, {"text": "x", "route": "other"}, []])
def test_invalid_training_rows(tmp_path, row):
    with pytest.raises(ValueError):
        load_rows(write_rows(tmp_path / "data.jsonl", [row]))


def test_split_is_stratified_reproducible_and_disjoint():
    rows = [{"text": f"{route}-{index}", "route": route} for route in ("small", "large") for index in range(10)]
    splits = split_rows(rows)
    assert splits == split_rows(rows)
    assert [len(splits[name]) for name in ("train", "validation", "test")] == [16, 2, 2]
    texts = [{row["text"] for row in group} for group in splits.values()]
    assert not (texts[0] & texts[1] or texts[0] & texts[2] or texts[1] & texts[2])
    assert set.union(*texts) == {row["text"] for row in rows}
    assert all({row["route"] for row in group} == {"small", "large"} for group in splits.values())
    with pytest.raises(ValueError, match="at least 10"):
        split_rows(rows[:4])


def test_split_cli_writes_fresh_output_and_refuses_overwrite(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("evaluation.common.RUNS_DIR", tmp_path)
    source = Path(data.__file__).with_name("examples.jsonl")
    monkeypatch.setattr("sys.argv", ["data", "--input", str(source)])
    data.main()
    result = capsys.readouterr()
    manifest = json.loads(result.out)
    output = Path(result.err.strip().removeprefix("Wrote "))
    assert output.parent.parent == tmp_path / "intent_router"
    assert manifest["unique_samples"] == 20
    train, validation = load_splits(output)
    assert len(train) == 16 and len(validation) == 2
    monkeypatch.setattr("sys.argv", ["data", "--input", str(source), "--output", str(output)])
    with pytest.raises(FileExistsError):
        data.main()
    assert load_splits(output) == (train, validation)


def test_training_rejects_leaking_or_single_class_splits(tmp_path):
    def rows(prefix):
        return [{"text": prefix + label, "route": label} for label in ("small", "large")]

    write_rows(tmp_path / "train.jsonl", rows("train"))
    write_rows(tmp_path / "validation.jsonl", rows("validation"))
    write_rows(tmp_path / "test.jsonl", rows("train"))
    with pytest.raises(ValueError, match="overlap"):
        load_splits(tmp_path)
    write_rows(tmp_path / "test.jsonl", rows("test")[:1])
    with pytest.raises(ValueError, match="both classes"):
        load_splits(tmp_path)


@pytest.mark.parametrize("key", ["prompt_hash", "base_model", "base_revision"])
def test_rejects_wrong_adapter_before_loading_weights(tmp_path, key):
    metadata = {"prompt_hash": PROMPT_HASH, "base_model": "model", "base_revision": "a"}
    metadata[key] = "incompatible"
    (tmp_path / "source.json").write_text(json.dumps({"model_id": "model", "revision": "a"}))
    (tmp_path / "router_metadata.json").write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="Adapter"):
        Router.load(tmp_path, tmp_path, "cpu")


def test_download_rejects_existing_directory_without_network(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.argv", ["download", "--output", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        download.main()
    assert exc.value.code == 2
    assert not list(tmp_path.iterdir())


def test_download_resume_requires_pinned_revision(tmp_path, monkeypatch):
    (tmp_path / "source.json").write_text(json.dumps({"model_id": MODEL_ID, "revision": "main"}))
    monkeypatch.setattr("sys.argv", ["download", "--output", str(tmp_path), "--resume"])
    monkeypatch.setattr("huggingface_hub.snapshot_download", lambda **kw: pytest.fail("unexpected download"))
    with pytest.raises(ValueError, match="commit SHA"):
        download.main()


@pytest.mark.parametrize("with_adapter", [False, True])
@pytest.mark.parametrize("custom_input", [False, True])
def test_evaluation_records_model_prompt_and_resolved_device(tmp_path, monkeypatch, with_adapter, custom_input):
    source = {"model_id": "model", "revision": "test"}
    (tmp_path / "source.json").write_text(json.dumps({**source, "other": "local-only"}))
    output = tmp_path / "quality.json"
    args = ["evaluate", "--model", str(tmp_path), "--output", str(output)]
    if custom_input:
        rows = write_rows(tmp_path / "cases.jsonl", [{"text": "hi", "route": "small"}])
        args.extend(["--input", str(rows)])
    if with_adapter:
        (tmp_path / "router_metadata.json").write_text("{}")
        args.extend(["--adapter", str(tmp_path)])
    monkeypatch.setattr("sys.argv", args)
    router = SimpleNamespace(
        device="cpu", predict=lambda _: SimpleNamespace(route="small", fallback=None, latency_ms=1),
    )
    monkeypatch.setattr(Router, "load", lambda *args: router)
    evaluate.main()
    result = json.loads(output.read_text())
    assert result["provisional_labels"] is (not custom_input)
    assert result["model"] == str(tmp_path)
    assert result["model_source"] == source
    assert result["prompt_hash"] == PROMPT_HASH
    assert result["runs"]["baseline"]["device"] == "cpu"
    if with_adapter:
        assert result["adapter"] == str(tmp_path)
        assert result["runs"]["adapter"]["device"] == "cpu"
    else:
        assert set(result["runs"]) == {"baseline"}


def test_loss_masking_excludes_prompt_and_padding():
    example = training_example(Tokenizer(), {"text": "hi", "route": "small"})
    assert example["input_ids"] == [1, 2, 3, 4, 10, 99]
    assert example["labels"] == [-100] * 4 + [10, 99]
    short = {"input_ids": [5, 99], "attention_mask": [1, 1], "labels": [5, 99]}
    batch = LabelCollator(99)([example, short])
    assert batch["labels"][1].tolist() == [5, 99] + [-100] * 4
    assert batch["attention_mask"][1].tolist() == [1, 1, 0, 0, 0, 0]


@pytest.mark.skipif(not (DEFAULT_MODEL / "tokenizer.json").exists(), reason="Local tokenizer not downloaded")
def test_real_qwen_tokenizer_preserves_assistant_prefix():
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(DEFAULT_MODEL, local_files_only=True)
    for route in ("small", "large"):
        example = training_example(tokenizer, {"text": "hello", "route": route})
        target = [token for token in example["labels"] if token != -100]
        assert tokenizer.decode(target, skip_special_tokens=True) == route
        assert target[-1] == tokenizer.eos_token_id


def test_over_budget_never_calls_model():
    tokenizer = SimpleNamespace(apply_chat_template=lambda *a, **kw: [1] * (MAX_INPUT_TOKENS + 1))
    prediction = Router(tokenizer, object(), "cpu").predict("long text")
    assert prediction.route == "large"
    assert prediction.fallback == "over_budget"


@pytest.mark.parametrize("route", ["small", "large"])
def test_exact_budget_generates_a_valid_label(route):
    tokenizer = Tokenizer()
    tokenizer.apply_chat_template = lambda *a, **kw: [1] * MAX_INPUT_TOKENS
    tokenizer.decode = lambda *a, **kw: route

    def generate(input_ids, **kwargs):
        assert input_ids.shape == (1, MAX_INPUT_TOKENS)
        assert kwargs["attention_mask"].shape == input_ids.shape
        return torch.cat([input_ids, torch.tensor([[10]])], dim=1)

    prediction = Router(tokenizer, SimpleNamespace(generate=generate), "cpu").predict("at budget")
    assert prediction.route == route
    assert prediction.input_tokens == MAX_INPUT_TOKENS
    assert prediction.fallback is None


def test_concurrent_predictions_serialize_generation():
    first_in_generation = Event()
    second_waiting = Event()
    allow_first_to_finish = Event()
    calls = []

    def generate(input_ids, **kwargs):
        calls.append(input_ids)
        if len(calls) == 1:
            first_in_generation.set()
            assert allow_first_to_finish.wait(5)
        return torch.cat([input_ids, torch.tensor([[10]])], dim=1)

    router = Router(Tokenizer(), SimpleNamespace(generate=generate), "cpu")
    lock = router.lock

    class ObservedLock:
        def __enter__(self):
            if first_in_generation.is_set():
                second_waiting.set()
            lock.acquire()

        def __exit__(self, *exception):
            lock.release()

    router.lock = ObservedLock()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(router.predict, "first")
        try:
            assert first_in_generation.wait(5)
            second = pool.submit(router.predict, "second")
            assert second_waiting.wait(5)
            assert len(calls) == 1
        finally:
            allow_first_to_finish.set()
        assert first.result().route == second.result().route == "small"
    assert len(calls) == 2


def test_invalid_generation_falls_back_and_disables_gradients():
    class Model:
        def generate(self, input_ids, **kwargs):
            assert not torch.is_grad_enabled()
            assert not kwargs["do_sample"]
            return torch.cat([input_ids, torch.tensor([[10]])], dim=1)

    tokenizer = Tokenizer()
    tokenizer.decode = lambda *a, **kw: "small or large"
    prediction = Router(tokenizer, Model(), "cpu").predict("hello")
    assert prediction.route == "large"
    assert prediction.fallback == "invalid_output"


def test_api_validation_and_success():
    router = SimpleNamespace(predict=lambda text: SimpleNamespace(route="small"))
    with TestClient(create_app(router=router)) as client:
        assert client.get("/health").json() == {"code": 0, "message": "ok", "data": {"status": "ok"}}
        assert client.post("/route", json={"text": "hello"}).json() == {
            "code": 0, "message": "ok", "data": {"route": "small"},
        }
        for payload in ({"text": ""}, {"text": " \n"}, {"text": 3}, {}, {"text": "x", "extra": 1}):
            response = client.post("/route", json=payload)
            assert response.status_code == 422
            error = response.json()
            assert error["code"] == 4000 and error["message"]
            assert "input" not in error["data"]["errors"][0]
        assert client.get("/route").json()["code"] == 4000


def test_unavailable_model_returns_503(monkeypatch):
    def fail(*args):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(Router, "load", fail)
    with TestClient(create_app()) as client:
        for response in (client.get("/health"), client.post("/route", json={"text": "hello"})):
            assert response.status_code == 503
            assert response.json() == {"code": 9000, "message": "Routing model unavailable", "data": None}
    with TestClient(create_app(router=SimpleNamespace(predict=fail))) as client:
        response = client.post("/route", json={"text": "hello"})
        assert response.status_code == 503
        assert response.json() == {"code": 9000, "message": "Routing inference unavailable", "data": None}


def test_evaluation_metrics_count_dangerous_misrouting():
    records = [
        {"expected": "small", "route": "small", "fallback": None, "latency_ms": 10},
        {"expected": "large", "route": "small", "fallback": None, "latency_ms": 20},
        {"expected": "large", "route": "large", "fallback": "invalid_output", "latency_ms": 30},
    ]
    summary = summarize(records)
    assert summary["large_misrouted_to_small_rate"] == 0.5
    assert summary["small_routing_rate"] == pytest.approx(2 / 3)
    assert summary["macro_f1"] == pytest.approx(2 / 3)
    assert summary["fallback_count"] == 1
    assert summary["latency_ms_p50"] == 20
    assert summary["latency_ms_p95"] == 29
    assert summary["latency_ms_p99"] == pytest.approx(29.8)


def test_quality_separates_boundary_errors_and_missing_denominators():
    quality = summarize_quality([
        {"category": "routine", "expected": "small", "route": "small"},
        {"category": "boundary", "expected": "large", "route": "small"},
    ])
    assert quality["sample_count"] == 2
    assert quality["by_category"]["boundary"]["large_misrouted_to_small_rate"] == 1
    assert quality["by_category"]["routine"]["large_misrouted_to_small_rate"] is None
