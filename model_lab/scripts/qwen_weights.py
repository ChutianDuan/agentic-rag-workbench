"""Check the shards of a local Qwen model. Network access requires --pull."""

import argparse
import json
from pathlib import Path
import subprocess

from project_paths import ASSETS_DIR


def check_shards(model: Path) -> tuple[int, int]:
    index = json.loads((model / "model.safetensors.index.json").read_text(encoding="utf-8"))
    mapping = index.get("weight_map") if isinstance(index, dict) else None
    if not isinstance(mapping, dict) or not mapping:
        raise ValueError("Expected a non-empty weight_map in the safetensors index")

    shards: dict[str, set[str]] = {}
    for key, name in mapping.items():
        if not isinstance(name, str) or Path(name).name != name or not name.endswith(".safetensors"):
            raise ValueError(f"Invalid shard name: {name}")
        shards.setdefault(name, set()).add(key)

    total_bytes = 0
    for name, keys in sorted(shards.items()):
        path = model / name
        size = path.stat().st_size
        with path.open("rb") as source:
            header_bytes = int.from_bytes(source.read(8), "little")
            if not 0 < header_bytes <= min(size - 8, 100_000_000):
                raise ValueError(f"{name}: incomplete shard or Git LFS pointer")
            header = json.loads(source.read(header_bytes))
        if not isinstance(header, dict) or set(header) - {"__metadata__"} != keys:
            raise ValueError(f"{name}: tensor names do not match the index")
        try:
            data_end = max(header[key]["data_offsets"][1] for key in keys)
        except (TypeError, IndexError, KeyError) as exc:
            raise ValueError(f"{name}: invalid tensor offsets") from exc
        if data_end != size - 8 - header_bytes:
            raise ValueError(f"{name}: shard length does not match the header")
        total_bytes += size
    return len(shards), total_bytes


def pull_weights(model: Path) -> None:
    if not (model / ".git").exists():
        raise ValueError("Run --pull only in a local Git LFS model clone")
    status = subprocess.check_output(["git", "status", "--porcelain"], cwd=model)
    if status:
        raise ValueError("Model clone has local changes, refusing to pull")
    subprocess.run(["git", "lfs", "pull", "--include=*.safetensors"], cwd=model, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", nargs="?", type=Path, default=ASSETS_DIR / "models" / "Qwen3.5-27B-FP8")
    parser.add_argument("--pull", action="store_true", help="Run git lfs pull once before checking")
    args = parser.parse_args()
    try:
        if args.pull:
            pull_weights(args.model)
        count, size = check_shards(args.model)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    print(f"{args.model}: {count} shards, {size:,} bytes. Index, headers and lengths checked.")


if __name__ == "__main__":
    main()
