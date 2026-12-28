#!/usr/bin/env bash
set -euo pipefail

if [[ -n "${CONDA_PREFIX:-}" ]]; then
    export LD_LIBRARY_PATH="${CONDA_PREFIX}/lib${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
fi
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES-4,5}"
export HF_HUB_OFFLINE=1
export TOKENIZERS_PARALLELISM=false
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$project_dir"
exec python -m training.intent_router.serve "$@"
