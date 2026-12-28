#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

# shellcheck source=scripts/env.sh
source "${REPO_ROOT}/scripts/env.sh"
load_dotenv "${REPO_ROOT}/.env"
activate_python_env \
  "${RAG_API_ENV:-rag-api}" \
  "${RAG_API_VENV:-${REPO_ROOT}/.venv}" \
  "test"

if ! python3 -c "import pytest" >/dev/null 2>&1; then
  echo "[ERROR] pytest is not installed in the active Python environment" >&2
  echo "        Run: pip install -r application/rag/requirements-dev.txt" >&2
  exit 1
fi

python3 -m compileall -q application/rag training evaluation tests scripts project_paths.py
python3 -m pytest tests

for script in scripts/*.sh application/gateway/scripts/*.sh training/*/*.sh; do
  [ -f "$script" ] || continue
  bash -n "$script"
done

if command -v npm >/dev/null 2>&1; then
  (cd application/frontend && npm run lint && npm test && npm run build -- --outDir "$(mktemp -d -t model-lab-web.XXXXXXXX)")
else
  echo "[WARN] npm is not installed; skipping frontend build"
fi
