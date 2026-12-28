"""Resolve local model assets independently of the current working directory."""

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
ASSETS_DIR = (PROJECT_ROOT / Path(os.getenv("MODEL_ASSETS_DIR") or "assets").expanduser()).resolve()
