"""Qwen task-complexity routing and LoRA training tools."""

from pathlib import Path

from project_paths import ASSETS_DIR

MODEL_ID = "Qwen/Qwen2.5-0.5B-Instruct"
DEFAULT_MODEL = ASSETS_DIR / "models" / MODEL_ID.split("/")[-1]
DEFAULT_CASES = Path(__file__).with_name("benchmark_cases.jsonl")
