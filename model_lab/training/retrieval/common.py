from __future__ import annotations

import csv
import json
import os
import random
from pathlib import Path
from typing import Iterable, Iterator

from project_paths import ASSETS_DIR, PROJECT_ROOT

RUN_DIR = PROJECT_ROOT / "runs" / "retrieval"
DATA_DIR = RUN_DIR / "data"
SPLIT_DIR = RUN_DIR / "split"
QUERY_PROMPT = "Instruct: Given a query, retrieve documents that answer the query\nQuery: "


def project_path(path: str | os.PathLike[str]) -> Path:
    return PROJECT_ROOT / Path(path).expanduser()


def resolve_model_or_path(value: str) -> str:
    p = Path(value).expanduser()
    if p.is_absolute():
        return str(p)

    project_candidate = PROJECT_ROOT / p
    if value.startswith((".", "runs/", "assets/")) or project_candidate.exists():
        return str(project_candidate)

    return value


def ensure_dir(path: str | os.PathLike[str]) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def check_new_outputs(*paths: Path) -> None:
    """Check every destination before starting a multi-file export."""
    if len(set(p.resolve() for p in paths)) != len(paths):
        raise ValueError("Each output must have a distinct path.")
    for path in paths:
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"Output already exists: {path}. Choose a new path.")


def normalize_text(text: object) -> str:
    if text is None:
        return ""
    return " ".join(str(text).split())


def normalize_prefix(prefix: str) -> str:
    """Interpret escaped separators identically in CLI arguments and service settings."""
    return (prefix or "").replace("\\n", "\n").replace("\\r", "\r").replace("\\t", "\t")


def format_query(text: str, query_prompt: str) -> str:
    return normalize_prefix(query_prompt) + normalize_text(text)


def format_doc(text: str, doc_prompt: str) -> str:
    return normalize_prefix(doc_prompt) + normalize_text(text)


def encode_texts(np, model, texts: list[str], batch_size: int, normalize_embeddings: bool):
    embeddings = model.encode(
        texts,
        batch_size=batch_size,
        show_progress_bar=True,
        convert_to_numpy=True,
        normalize_embeddings=normalize_embeddings,
    )
    vectors = np.asarray(embeddings, dtype=np.float32)
    if vectors.ndim != 2 or len(vectors) != len(texts) or not vectors.shape[1]:
        raise ValueError(f"Expected one embedding per input, got shape {vectors.shape}")
    if not np.isfinite(vectors).all():
        raise ValueError("Embeddings contain NaN or infinity.")
    return vectors


def get_topk_indices(np, scores, k: int):
    n = scores.shape[0]
    if k <= 0:
        raise ValueError("k must be positive")
    if k >= n:
        return np.argsort(-scores, kind="stable")
    # argpartition alone can choose arbitrary candidates at a tied cutoff.
    cutoff = np.partition(scores, n - k)[n - k]
    better = np.flatnonzero(scores > cutoff)
    tied = np.flatnonzero(scores == cutoff)[: k - len(better)]
    indices = np.concatenate((better, tied))
    return indices[np.argsort(-scores[indices], kind="stable")]


def iter_jsonl(path: str | os.PathLike[str]) -> Iterator[dict]:
    with open(path, "r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in {path}:{line_no}") from exc
            if not isinstance(row, dict):
                raise ValueError(f"Expected a JSON object in {path}:{line_no}")
            yield row


def read_jsonl(path: str | os.PathLike[str]) -> list[dict]:
    return list(iter_jsonl(path))


def load_triplets(path: str | os.PathLike[str]) -> list[dict[str, str]]:
    triplets = []
    for row in iter_jsonl(path):
        query = normalize_text(row.get("query", ""))
        positive = normalize_text(row.get("positive", ""))
        negative = normalize_text(row.get("negative", ""))
        if query and positive and negative and positive != negative:
            triplets.append({"query": query, "positive": positive, "negative": negative})
    if not triplets:
        raise ValueError(f"No valid triplets found in: {path}")
    return triplets


def write_json(path: str | os.PathLike[str], obj: object) -> None:
    p = Path(path)
    ensure_dir(p.parent)
    with open(p, "x", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def write_jsonl(path: str | os.PathLike[str], rows: Iterable[dict]) -> None:
    p = Path(path)
    ensure_dir(p.parent)
    with open(p, "x", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def append_jsonl(path: str | os.PathLike[str], obj: dict) -> None:
    p = Path(path)
    ensure_dir(p.parent)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def iter_tsv_2col(path: str | os.PathLike[str], min_text_len: int = 1) -> Iterator[tuple[str, str]]:
    with open(path, "r", encoding="utf-8") as f:
        reader = csv.reader(f, delimiter="\t")
        for row in reader:
            if not row or len(row) < 2:
                continue
            item_id = str(row[0]).strip()
            text = normalize_text("\t".join(row[1:]))
            if item_id and text and len(text) >= min_text_len:
                yield item_id, text


def parse_bool(value: str | bool) -> bool:
    if isinstance(value, bool):
        return value
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "y", "on"}:
        return True
    if lowered in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {value}")


def add_bool_arg(parser, name: str, default: bool, help_text: str) -> None:
    parser.add_argument(
        f"--{name.replace('_', '-')}",
        dest=name,
        type=parse_bool,
        default=default,
        metavar="{true,false}",
        help=f"{help_text} Default: {default}.",
    )


def parse_int_tuple(value: str) -> tuple[int, ...]:
    return tuple(int(x.strip()) for x in value.split(",") if x.strip())


def parse_float_tuple(value: str) -> tuple[float, ...]:
    return tuple(float(x.strip()) for x in value.split(",") if x.strip())


def set_seed(seed: int) -> None:
    import numpy as np
    import torch

    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)


def latest_checkpoint_state(run_dir: str | os.PathLike[str]) -> Path | None:
    run_path = Path(run_dir)
    final_state = run_path / "trainer_state.json"
    if final_state.is_file():
        return final_state

    candidates = list(run_path.glob("checkpoint-*/trainer_state.json"))
    if not candidates:
        return None

    def checkpoint_step(path: Path) -> int:
        name = path.parent.name
        try:
            return int(name.split("-", 1)[1])
        except Exception:
            return -1

    return max(candidates, key=checkpoint_step)
