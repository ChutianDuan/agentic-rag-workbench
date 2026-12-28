from __future__ import annotations

import json
import runpy
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import numpy as np
import pytest
import requests

from application.rag.core import config
from application.rag.core.errors import AppError
from application.rag.modules.ingest import embedding_service as embeddings
from training.retrieval import model as retrieval_model
from training.retrieval.cli import build_parser
from training.retrieval.common import QUERY_PROMPT, format_doc, format_query


def test_prefix_defaults_and_literal_newline(monkeypatch):
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args: None)
    monkeypatch.delenv("EMBEDDING_QUERY_PREFIX", raising=False)
    monkeypatch.setenv("EMBEDDING_PROVIDER", "kalm_local")
    assert runpy.run_path(config.__file__)["EMBEDDING_QUERY_PREFIX"] == QUERY_PROMPT
    monkeypatch.setenv("EMBEDDING_PROVIDER", "sentence_transformers")
    assert "web search query" in runpy.run_path(config.__file__)["EMBEDDING_QUERY_PREFIX"]
    monkeypatch.setenv("EMBEDDING_PROVIDER", "kalm_local")
    monkeypatch.setenv("EMBEDDING_QUERY_PREFIX", "custom\\nquery: ")
    prefix = runpy.run_path(config.__file__)["EMBEDDING_QUERY_PREFIX"]
    monkeypatch.setattr(embeddings, "EMBEDDING_QUERY_PREFIX", prefix)
    assert embeddings.format_query_for_embedding("hello") == "custom\nquery: hello"


@pytest.mark.parametrize("command", ["train", "mine-hard-negatives", "evaluate"])
def test_cli_and_deployed_prefixes_match(monkeypatch, command):
    query_prefix, doc_prefix = "Instruction\\nQuery: ", "Document\\t"
    monkeypatch.setattr(embeddings, "EMBEDDING_QUERY_PREFIX", query_prefix)
    monkeypatch.setattr(embeddings, "EMBEDDING_DOCUMENT_PREFIX", doc_prefix)
    args = build_parser().parse_args([
        command, "--query-prompt", query_prefix, "--doc-prompt", doc_prefix,
    ])
    assert args.query_prompt == "Instruction\nQuery: "
    assert args.doc_prompt == "Document\t"
    text = "a\nb   c"
    assert format_query(text, args.query_prompt) == embeddings.format_query_for_embedding(text)
    assert format_doc(text, args.doc_prompt) == embeddings.format_document_for_embedding(text)


@pytest.fixture()
def kalm_dir(tmp_path, monkeypatch):
    model_dir = tmp_path / ("m" * 150) / "final"
    model_dir.mkdir(parents=True)
    (model_dir / "config.json").write_text("{}")
    (model_dir / "model.safetensors").write_bytes(b"fixture")
    monkeypatch.setattr(embeddings, "EMBEDDING_PROVIDER", "kalm_local")
    monkeypatch.setattr(embeddings, "EMBEDDING_MODEL", str(model_dir))
    monkeypatch.setattr(embeddings, "EMBEDDING_DEVICE", "cpu")
    monkeypatch.setattr(embeddings, "EMBEDDING_NORMALIZE", True)
    monkeypatch.setattr(embeddings, "EMBEDDING_QUERY_PREFIX", QUERY_PROMPT.replace("\n", "\\n"))
    monkeypatch.setattr(embeddings, "EMBEDDING_DOCUMENT_PREFIX", "")
    monkeypatch.setattr(embeddings, "_model", None)
    return model_dir


def test_kalm_first_load_is_single_and_inference_is_frozen(kalm_dir, monkeypatch):
    torch = pytest.importorskip("torch")
    calls = []
    seen = []
    ready = threading.Barrier(4)

    class FakeModel:
        training = True

        def eval(self):
            self.training = False
            return self

        def encode(self, texts, **kwargs):
            assert not torch.is_grad_enabled()
            assert not self.training
            assert kwargs["normalize_embeddings"]
            seen.extend(texts)
            return np.ones((len(texts), 2), dtype=np.float64)

    def load_model(path, *, device, max_seq_length, local_files_only):
        calls.append((path, device, max_seq_length, local_files_only))
        time.sleep(0.02)
        return FakeModel()

    def query(_):
        ready.wait(timeout=5)
        return embeddings.embed_query("  hello  \n world")

    monkeypatch.setattr(retrieval_model, "load_embedding_model", load_model)
    with ThreadPoolExecutor(max_workers=4) as executor:
        vectors = list(executor.map(query, range(4)))
    docs = embeddings.embed_documents(["   document  one  ", "document\ntwo"])
    assert all(vec.shape == (2,) and vec.dtype == np.float32 for vec in vectors)
    assert docs.shape == (2, 2) and docs.dtype == np.float32
    assert calls == [(str(kalm_dir), "cpu", 256, True)]
    assert seen == [QUERY_PROMPT + "hello world"] * 4 + ["document one", "document two"]


def test_kalm_model_id_is_short_and_tracks_input_space(kalm_dir, tmp_path, monkeypatch):
    initial = embeddings.get_embedding_model_name()
    assert initial.startswith("kalm_local:") and len(initial) <= 128
    assert str(tmp_path) not in initial
    assert initial == embeddings.get_embedding_model_name()
    monkeypatch.setattr(embeddings, "EMBEDDING_QUERY_PREFIX", QUERY_PROMPT)
    assert embeddings.get_embedding_model_name() == initial
    pooling = kalm_dir / "1_Pooling"
    pooling.mkdir()
    (pooling / "config.json").write_text("{}")
    embeddings._kalm_index_id.cache_clear()
    updated = embeddings.get_embedding_model_name()
    assert updated != initial
    monkeypatch.setattr(embeddings, "EMBEDDING_DOCUMENT_PREFIX", "doc: ")
    assert embeddings.get_embedding_model_name() != updated
    monkeypatch.setattr(embeddings, "EMBEDDING_DOCUMENT_PREFIX", "")
    monkeypatch.setattr(embeddings, "EMBEDDING_NORMALIZE", False)
    assert embeddings.get_embedding_model_name() != updated
    monkeypatch.setattr(embeddings, "EMBEDDING_NORMALIZE", True)
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    (adapter / "adapter_config.json").write_text(json.dumps({"base_model_name_or_path": str(kalm_dir)}))
    (adapter / "adapter_model.safetensors").write_bytes(b"fixture")
    monkeypatch.setattr(embeddings, "EMBEDDING_MODEL", str(adapter))
    assert embeddings.get_embedding_model_name() != updated
    monkeypatch.setattr(embeddings, "EMBEDDING_PROVIDER", "sentence_transformers")
    monkeypatch.setattr(embeddings, "EMBEDDING_MODEL", "org/base")
    assert embeddings.get_embedding_model_name() == "org/base"
    monkeypatch.setattr(embeddings, "EMBEDDING_MODEL", str(kalm_dir))
    assert len(embeddings.get_embedding_model_name()) <= 128
    assert embeddings.get_embedding_model_name() != initial


def test_invalid_adapter_metadata_is_a_configuration_error(kalm_dir):
    (kalm_dir / "adapter_config.json").write_text("[]")
    with pytest.raises(AppError, match="base_model_name_or_path"):
        embeddings.get_embedding_model_name()


@pytest.mark.parametrize("source_still_exists", [True, False])
def test_kalm_adapter_uses_the_project_base_only(kalm_dir, tmp_path, monkeypatch, source_still_exists):
    project = tmp_path / "assets"
    base = project / "models/kalm_embedding"
    base.mkdir(parents=True)
    (base / "config.json").write_text("{}")
    external = tmp_path / "external/models/kalm_embedding"
    if source_still_exists:
        external.mkdir(parents=True)
        (external / "config.json").write_text("{}")
    monkeypatch.setattr(retrieval_model, "ASSETS_DIR", project)
    config = kalm_dir / "adapter_config.json"
    config.write_text(json.dumps({"base_model_name_or_path": str(external)}))
    (kalm_dir / "adapter_model.safetensors").write_bytes(b"fixture")
    assert retrieval_model.embedding_sources(str(kalm_dir), local_files_only=True) == (kalm_dir, base)
    assert json.loads(config.read_text())["base_model_name_or_path"] == str(external)
    monkeypatch.setattr(retrieval_model, "ASSETS_DIR", tmp_path / "empty")
    with pytest.raises(FileNotFoundError):
        retrieval_model.embedding_sources(str(kalm_dir), local_files_only=True)


@pytest.mark.parametrize("value", ["", "org/model", "https://models.invalid/example"])
def test_kalm_rejects_nonlocal_models_and_adapter_bases(kalm_dir, monkeypatch, value):
    monkeypatch.setattr(embeddings, "EMBEDDING_MODEL", value)
    with pytest.raises(AppError) as error:
        embeddings.embed_query("test")
    assert error.value.http_status == 500
    (kalm_dir / "adapter_config.json").write_text(json.dumps({"base_model_name_or_path": value}))
    monkeypatch.setattr(embeddings, "EMBEDDING_MODEL", str(kalm_dir))
    with pytest.raises(AppError):
        embeddings.embed_documents(["test"])


def test_failed_load_does_not_poison_the_cache(kalm_dir, monkeypatch):
    attempts = []

    class Model:
        def eval(self):
            return self

        def encode(self, texts, **kwargs):
            return np.zeros((len(texts), 3))

    def load_model(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            raise ImportError("peft missing")
        return Model()

    monkeypatch.setattr(retrieval_model, "load_embedding_model", load_model)
    with pytest.raises(AppError, match="peft"):
        embeddings.embed_query("try")
    result = embeddings.embed_query("retry")
    assert result.shape == (3,)
    assert len(attempts) == 2


@pytest.fixture()
def remote_embeddings(monkeypatch):
    monkeypatch.setattr(embeddings, "EMBEDDING_PROVIDER", "openai_compatible")
    monkeypatch.setattr(embeddings, "EMBEDDING_BASE_URL", "https://embedding.invalid")
    monkeypatch.setattr(embeddings, "EMBEDDING_MODEL", "test")
    monkeypatch.setattr(embeddings, "EMBEDDING_NORMALIZE", True)
    monkeypatch.setattr(embeddings, "EMBEDDING_DOCUMENT_PREFIX", "")

    def embed(rows):
        def post(url, **kwargs):
            assert kwargs["json"]["input"] == ["first", "second"]
            return SimpleNamespace(status_code=200, json=lambda: {"data": rows})

        monkeypatch.setattr(embeddings.http_client, "post", post)
        return embeddings.embed_documents(["first", "second"])

    return embed


def test_remote_vectors_follow_input_order_with_or_without_indices(remote_embeddings):
    ordered = [{"embedding": [3.0, 4.0]}, {"embedding": [2, 0]}]
    shuffled = [{**ordered[1], "index": 1}, {**ordered[0], "index": 0}]
    for rows in (ordered, shuffled):
        result = remote_embeddings(rows)
        assert result.dtype == np.float32
        np.testing.assert_allclose(result, [[0.6, 0.8], [1.0, 0.0]], atol=1e-6)


@pytest.mark.parametrize(("failure", "expected"), [
    (403, "status=403"), (307, "status=307"), (200, "not valid json"),
    (requests.Timeout("private"), "timed out"),
    (requests.ConnectionError("private"), "ConnectionError"),
])
def test_embedding_errors_keep_status_without_echoing_secrets(remote_embeddings, monkeypatch, failure, expected):
    monkeypatch.setattr(embeddings, "EMBEDDING_API_KEY", "private")

    def post(url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer private"
        assert kwargs["allow_redirects"] is False
        if isinstance(failure, Exception):
            raise failure
        return SimpleNamespace(status_code=failure, text="private", json=lambda: json.loads("private"))

    monkeypatch.setattr(embeddings.http_client, "post", post)
    with pytest.raises(AppError, match=expected) as exc:
        embeddings.embed_query("test")
    assert exc.value.http_status == 502
    assert "private" not in str(exc.value)


@pytest.mark.parametrize("rows", [
    [{"index": 0, "embedding": [1]}, {"index": 0, "embedding": [2]}],
    [{"index": 0, "embedding": [1]}, {"embedding": [2]}],
    [{"index": 1, "embedding": [1]}, {"index": 2, "embedding": [2]}],
    [{"index": False, "embedding": [1]}, {"index": 1, "embedding": [2]}],
    [{"embedding": []}, {"embedding": []}],
    [{"embedding": [1]}, {"embedding": [2, 3]}],
    [{"embedding": [1, None]}, {"embedding": [2, 3]}],
    [{"embedding": [float("inf")]}, {"embedding": [2]}],
    [{"embedding": ["1"]}, {"embedding": [2]}],
    [{"embedding": [1e100]}, {"embedding": [2]}],
    [None, None],
    "ab",
])
def test_invalid_remote_embeddings_fail_before_indexing(remote_embeddings, rows):
    with pytest.raises(AppError) as error:
        remote_embeddings(rows)
    assert error.value.http_status == 502
