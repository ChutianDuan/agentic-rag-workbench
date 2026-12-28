"""Download an explicitly requested, revision-pinned official model."""

import argparse
import json
import re
import sys
from pathlib import Path

from evaluation.common import run_path

from . import DEFAULT_MODEL, MODEL_ID
from .core import model_source


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.resume and not args.output:
        parser.error("--resume requires --output pointing to the interrupted download")
    if not args.output:
        args.output = run_path("intent_router", DEFAULT_MODEL.name)
    if args.output.exists() and not args.resume:
        parser.error(f"Refusing to overwrite {args.output}")
    from huggingface_hub import HfApi, snapshot_download

    if args.resume:
        metadata = model_source(args.output)
        if metadata["model_id"] != MODEL_ID:
            raise ValueError("Refusing to resume a different model")
        revision = metadata["revision"]
    else:
        revision = HfApi().model_info(MODEL_ID).sha
    if not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Downloading requires a pinned 40-character commit SHA")
    if not args.resume:
        args.output.mkdir(parents=True, exist_ok=False)
        (args.output / "source.json").write_text(
            json.dumps({"model_id": MODEL_ID, "revision": revision}, indent=2) + "\n",
            encoding="utf-8",
        )
    print(f"Downloading {MODEL_ID} to {args.output}", file=sys.stderr)
    snapshot_download(
        repo_id=MODEL_ID,
        revision=revision,
        local_dir=args.output,
        allow_patterns=["*.json", "*.safetensors", "merges.txt", "README.md", "LICENSE*"],
        max_workers=2,
    )
    print(json.dumps({"model_path": str(args.output.resolve()), "revision": revision}))


if __name__ == "__main__":
    main()
