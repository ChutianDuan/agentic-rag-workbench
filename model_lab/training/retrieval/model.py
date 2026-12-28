from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from .common import ASSETS_DIR, resolve_model_or_path

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer


def embedding_sources(model_path: str, *, local_files_only: bool) -> tuple[Path, ...]:
    """Resolve the model directory and, for PEFT, the base it depends on."""
    if not model_path.strip():
        raise ValueError("An embedding model path is required.")
    model = Path(resolve_model_or_path(model_path))
    if (local_files_only or model.is_absolute()) and not model.is_dir():
        raise FileNotFoundError(f"Local embedding model not found: {model}")

    adapter = model / "adapter_config.json"
    if not adapter.is_file():
        if local_files_only and not (model / "config.json").is_file():
            raise FileNotFoundError(f"Missing local model config in {model}")
        return (model,)

    with adapter.open(encoding="utf-8") as handle:
        config = json.load(handle)
    raw_base = config.get("base_model_name_or_path") if isinstance(config, dict) else None
    if not isinstance(raw_base, str) or not raw_base.strip():
        raise ValueError(f"Missing base_model_name_or_path in {adapter}")
    base = Path(resolve_model_or_path(raw_base))
    # KaLM exports record the training host's absolute path. Always use this
    # project's copy, even when the original host directory is still mounted.
    if base.is_absolute() and base.parts[-2:] == ("models", "kalm_embedding"):
        base = ASSETS_DIR / "models" / "kalm_embedding"
    if base.is_absolute() and not base.is_dir():
        raise FileNotFoundError(f"Adapter base model not found: {base}")

    if local_files_only:
        if not base.is_dir() or not (base / "config.json").is_file():
            raise FileNotFoundError(f"Local adapter base model not found: {base}")
        if (base / "adapter_config.json").exists():
            raise ValueError("The adapter base must be a full local embedding model.")
        if not any((model / name).is_file() for name in ("adapter_model.safetensors", "adapter_model.bin")):
            raise FileNotFoundError(f"Missing local adapter weights in {model}")
    return model, base


def load_embedding_model(
    model_path: str,
    *,
    device: str,
    max_seq_length: int,
    model_kwargs: dict | None = None,
    local_files_only: bool = False,
) -> SentenceTransformer:
    sources = embedding_sources(model_path, local_files_only=local_files_only)
    from sentence_transformers import SentenceTransformer

    # Load the resolved base explicitly so PEFT never guesses a remote source.
    base = sources[-1]
    model = SentenceTransformer(
        str(base),
        device=device,
        trust_remote_code=base.is_dir(),
        local_files_only=local_files_only,
        model_kwargs=model_kwargs,
    )
    if len(sources) == 2:
        model.load_adapter(str(sources[0]), adapter_kwargs={"local_files_only": local_files_only})
        model.transformers_model.peft_config["default"].base_model_name_or_path = str(base)
    model.max_seq_length = max_seq_length
    return model
