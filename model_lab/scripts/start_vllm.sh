#!/usr/bin/env bash
set +x
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

source "${REPO_ROOT}/scripts/env.sh"
load_dotenv "${REPO_ROOT}/.env"

check_remote_api() {
  local base="${LLM_BASE_URL:-}" header="" status
  if [[ ! "$base" =~ ^https?://[^/?#@[:space:]]+(/[^?#[:space:]]*)?$ || "$base" =~ /chat/completions/?$ ]]; then
    echo "[ERROR] Set LLM_BASE_URL to the API base without credentials, query or fragment" >&2
    return 1
  fi
  if [[ ! "${LLM_MODEL:-}" =~ [^[:space:]] ]]; then
    echo "[ERROR] LLM_MODEL is required for API mode" >&2
    return 1
  fi

  echo "[INFO] LLM_PROVIDER=api"
  is_true "${LLM_API_CHECK:-true}" || return 0
  if ! command -v curl >/dev/null 2>&1; then
    echo "[WARN] curl is unavailable for the API check" >&2
    ! is_true "${LLM_API_CHECK_STRICT:-false}"
    return
  fi
  if [ -n "${LLM_API_KEY:-}" ]; then
    if [[ "$LLM_API_KEY" == *$'\n'* || "$LLM_API_KEY" == *$'\r'* ]]; then
      echo "[ERROR] LLM_API_KEY must be a single line" >&2
      return 1
    fi
    header="Authorization: Bearer $LLM_API_KEY"
  fi
  # Read the header from stdin to keep the key out of the process arguments.
  status=$(printf '%s\n' "$header" | curl -q -s --max-time 10 -H @- \
    -o /dev/null -w '%{http_code}' "${base%/}/models") || status=000
  if [[ "$status" =~ ^2[0-9][0-9]$ ]]; then
    echo "[OK] LLM API /models reachable"
    return 0
  fi
  [[ "$status" =~ ^[0-9]{3}$ ]] || status=000
  echo "[WARN] LLM API /models check failed (HTTP $status), verify endpoint and credential" >&2
  ! is_true "${LLM_API_CHECK_STRICT:-false}"
}

case "${LLM_PROVIDER-api}" in
  api) check_remote_api; exit 0 ;;
  local) ;;
  *) echo "[ERROR] LLM_PROVIDER must be api or local" >&2; exit 1 ;;
esac

if [[ ! "${VLLM_MODEL_PATH:-}" =~ [^[:space:]] || ! "${VLLM_SERVED_MODEL_NAME:-}" =~ [^[:space:]] ]]; then
  echo "[ERROR] VLLM_MODEL_PATH and VLLM_SERVED_MODEL_NAME are required for local mode" >&2
  exit 1
fi
for option in "$@"; do
  case "$option" in
    --api-key|--api-key=*|--api_key|--api_key=*)
      echo "[ERROR] Set VLLM_API_KEY in the environment" >&2
      exit 1
      ;;
  esac
done

# vLLM reads VLLM_API_KEY natively. Never put secrets in its CLI or logs.
unset LLM_API_KEY ROUTER_LLM_API_KEY EMBEDDING_API_KEY
activate_python_env "${VLLM_ENV:-vllm-qwen35}" "${VLLM_VENV:-}" "vllm"
configure_cuda_visibility "vllm" false "${VLLM_CUDA_VISIBLE_DEVICES:-}"

CMD=(
  vllm serve "$VLLM_MODEL_PATH"
  --host "${VLLM_HOST:-127.0.0.1}"
  --port "${VLLM_PORT:-9000}"
  --served-model-name "$VLLM_SERVED_MODEL_NAME"
  --dtype "${VLLM_DTYPE:-auto}"
  --tensor-parallel-size "${VLLM_TENSOR_PARALLEL_SIZE:-1}"
  --gpu-memory-utilization "${VLLM_GPU_MEMORY_UTILIZATION:-0.9}"
  --generation-config vllm
)
if [ -n "${VLLM_MAX_MODEL_LEN:-}" ]; then
  CMD+=(--max-model-len "$VLLM_MAX_MODEL_LEN")
fi

exec "${CMD[@]}" "$@"
