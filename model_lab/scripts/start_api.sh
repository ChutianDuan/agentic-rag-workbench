#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

cd "$REPO_ROOT"

source "${REPO_ROOT}/scripts/env.sh"
load_dotenv "${REPO_ROOT}/.env"
activate_python_env "${RAG_API_ENV:-rag-api}" "${RAG_API_VENV:-${REPO_ROOT}/.venv}" "api"

API_DISABLE_CUDA="${API_DISABLE_CUDA:-${PYTHON_DISABLE_CUDA:-false}}"
API_CUDA_VISIBLE_DEVICES="${API_CUDA_VISIBLE_DEVICES:-${PYTHON_CUDA_VISIBLE_DEVICES:-}}"
configure_cuda_visibility "api" "$API_DISABLE_CUDA" "$API_CUDA_VISIBLE_DEVICES"

export PYTHONPATH="$REPO_ROOT"

APP_RELOAD="${APP_RELOAD:-false}"

UVICORN_ARGS=(
  python3 -m uvicorn application.rag.main:app
  --host "${APP_HOST:-127.0.0.1}"
  --port "${APP_PORT:-8000}"
)

if is_true "$APP_RELOAD"; then
  UVICORN_ARGS+=(--reload)
fi

exec "${UVICORN_ARGS[@]}"
