#!/usr/bin/env bash

# Shared helpers for scripts in this repository. This file is meant to be sourced.

load_dotenv() {
  local env_file="${1:-.env}"
  [ -f "$env_file" ] || return 0

  # Explicit process environment wins over .env, so commands such as
  # START_FRONTEND=true bash scripts/start_all.sh remain predictable.
  local -A exported_before=()
  local name
  while IFS= read -r name; do
    exported_before["$name"]="${!name}"
  done < <(compgen -e)

  local restore_allexport=false
  case "$-" in
    *a*) restore_allexport=true ;;
    *) set -a ;;
  esac

  # shellcheck disable=SC1090
  source "$env_file"

  if [ "$restore_allexport" = "false" ]; then
    set +a
  fi

  for name in "${!exported_before[@]}"; do
    printf -v "$name" '%s' "${exported_before[$name]}"
    export "$name"
  done
}

is_true() {
  case "${1:-}" in
    true|1|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}

service_base_url() {
  local override="$1" host="$2" port="$3"
  if [ -n "$override" ]; then
    printf '%s' "${override%/}"
    return
  fi
  case "$host" in
    ""|0.0.0.0) host=127.0.0.1 ;;
    ::|'[::]') host='[::1]' ;;
    \[*\]) ;;
    *:*) host="[$host]" ;;
  esac
  printf 'http://%s:%s' "$host" "$port"
}

resolve_service_urls() {
  PYTHON_BASE_URL="$(service_base_url "${PYTHON_BASE_URL:-}" "${APP_HOST:-}" "${APP_PORT:-8000}")"
  GATEWAY_BASE_URL="$(service_base_url "${GATEWAY_BASE_URL:-}" "${GATEWAY_LISTEN_HOST:-}" "${GATEWAY_LISTEN_PORT:-8080}")"
  FRONTEND_BASE_URL="$(service_base_url "${FRONTEND_BASE_URL:-}" "${FRONTEND_HOST:-}" "${FRONTEND_PORT:-5173}")"
  export PYTHON_BASE_URL GATEWAY_BASE_URL FRONTEND_BASE_URL
}

configure_cuda_visibility() {
  local label="$1"
  local disabled="${2:-false}"
  local devices="${3:-}"

  if is_true "$disabled"; then
    export CUDA_VISIBLE_DEVICES=""
  elif [ -n "$devices" ]; then
    export CUDA_VISIBLE_DEVICES="$devices"
  elif [ -z "${CUDA_VISIBLE_DEVICES+x}" ]; then
    export CUDA_VISIBLE_DEVICES=4,5
  fi

  echo "[INFO] ${label} CUDA_VISIBLE_DEVICES=${CUDA_VISIBLE_DEVICES-<unset>}"
}

configure_vcpkg_defaults() {
  if [ -n "${CMAKE_TOOLCHAIN_FILE:-}" ]; then
    return 0
  fi

  local roots=()
  if [ -n "${VCPKG_ROOT:-}" ]; then
    roots+=("${VCPKG_ROOT}")
  fi
  if [ -n "${VCPKG_INSTALLATION_ROOT:-}" ]; then
    roots+=("${VCPKG_INSTALLATION_ROOT}")
  fi
  if command -v vcpkg >/dev/null 2>&1; then
    local vcpkg_exe
    vcpkg_exe="$(command -v vcpkg)"
    roots+=("$(cd "$(dirname "${vcpkg_exe}")" && pwd)")
  fi
  if [ -n "${HOME:-}" ]; then
    roots+=("${HOME}/vcpkg")
  fi
  roots+=("/opt/vcpkg" "/usr/local/vcpkg")

  local root toolchain
  for root in "${roots[@]}"; do
    [ -n "${root}" ] || continue
    toolchain="${root}/scripts/buildsystems/vcpkg.cmake"
    if [ -f "${toolchain}" ]; then
      export VCPKG_ROOT="${VCPKG_ROOT:-${root}}"
      export CMAKE_TOOLCHAIN_FILE="${toolchain}"
      if [ -x "${root}/vcpkg" ]; then
        case ":${PATH}:" in
          *":${root}:"*) ;;
          *) export PATH="${root}:${PATH}" ;;
        esac
      fi
      echo "[INFO] using vcpkg toolchain: ${CMAKE_TOOLCHAIN_FILE}"
      return 0
    fi
  done

  return 0
}

activate_python_env() {
  local env_name="$1"
  local venv_path="$2"
  local label="$3"

  if [ -n "${VIRTUAL_ENV:-}" ]; then
    if [ -z "$venv_path" ] || [ "${VIRTUAL_ENV}" = "$venv_path" ]; then
      echo "[INFO] ${label} using active virtualenv: ${VIRTUAL_ENV}"
      return 0
    fi
    echo "[INFO] ${label} active virtualenv differs; requested=${venv_path} active=${VIRTUAL_ENV}"
  fi

  if [ -n "${CONDA_DEFAULT_ENV:-}" ] && [ -n "$env_name" ] && [ "${CONDA_DEFAULT_ENV}" = "$env_name" ]; then
    echo "[INFO] ${label} using active conda env: ${CONDA_DEFAULT_ENV}"
    return 0
  fi

  if [ -n "$env_name" ]; then
    if command -v conda >/dev/null 2>&1; then
      local conda_base
      if conda_base="$(conda info --base 2>/dev/null)" && [ -f "${conda_base}/etc/profile.d/conda.sh" ]; then
        # shellcheck disable=SC1091
        source "${conda_base}/etc/profile.d/conda.sh"
        if conda activate "$env_name" >/dev/null 2>&1; then
          echo "[INFO] ${label} activated conda env: ${env_name}"
          return 0
        fi
        echo "[WARN] ${label} conda env not found: ${env_name}"
      else
        echo "[WARN] ${label} conda is unavailable"
      fi
    fi
  fi

  if [ -n "$venv_path" ] && [ -f "${venv_path}/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "${venv_path}/bin/activate"
    echo "[INFO] ${label} activated venv: ${venv_path}"
    return 0
  fi

  echo "[WARN] ${label} no Python environment activated; using python from PATH"
  return 0
}

detect_gateway_api_key() {
  if [ -n "${GATEWAY_API_KEY:-}" ]; then
    printf "%s" "$GATEWAY_API_KEY"
    return
  fi

  local configured_keys="${GATEWAY_API_KEYS:-}"
  local first_entry="${configured_keys%%,*}"
  if [ -z "${first_entry:-}" ]; then
    return
  fi

  if [[ "$first_entry" == *"="* ]]; then
    printf "%s" "${first_entry#*=}"
    return
  fi
  printf "%s" "$first_entry"
}

build_gateway_auth_headers() {
  local key
  key="$(detect_gateway_api_key)"
  if [ -n "$key" ]; then
    printf '%s\n' "-H" "${GATEWAY_API_KEY_HEADER:-X-API-Key}: ${key}"
  fi
}

response_field() {
  python3 -c '
import json, re, sys
payload = json.load(sys.stdin)
if payload.get("code") != 0:
    raise SystemExit(payload.get("message") or "gateway request failed")
field = sys.argv[1]
value = payload["data"][field]
valid = (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
         if field == "task_id" else type(value) is int and value > 0)
if not valid:
    raise SystemExit(f"invalid {field} in gateway response")
print(value)
' "$1"
}

verify_indexed_document() {
  local doc_id="$1" user_id="$2"
  shift 2
  curl -fsS "$@" "${GATEWAY_BASE_URL}/v1/documents/${doc_id}" | python3 -c '
import json, sys
payload = json.load(sys.stdin)
doc = payload.get("data") or {}
if (payload.get("code") != 0 or doc.get("doc_id") != int(sys.argv[1])
        or doc.get("user_id") != int(sys.argv[2]) or doc.get("index_status") != "indexed"):
    raise SystemExit("uploaded document or owner mismatch, or index is not ready")
' "$doc_id" "$user_id"
}

poll_gateway_task() {
  local base_url="$1"
  local task_id="$2"
  local label="$3"
  local max_rounds="${4:-90}"
  shift 4 || true
  local auth_headers=("$@")
  local status_url="${base_url}/v1/tasks/${task_id}"

  for _ in $(seq 1 "$max_rounds"); do
    local task_resp
    task_resp="$(curl -fsS "${auth_headers[@]}" "$status_url")"
    echo "$task_resp"

    local state child next_stage fields
    fields="$(printf "%s" "$task_resp" | python3 -c '
import json, sys
payload = json.load(sys.stdin)
if payload["code"] != 0:
    raise SystemExit(payload["message"])
task = payload["data"]
meta = task.get("meta") or {}
print(task["state"], meta.get("embedding_task_id") or "-", meta.get("next_stage") or "-")
')"
    read -r state child next_stage <<< "$fields"
    if [ "$state" = "SUCCESS" ]; then
      if [ "$child" != "-" ]; then
        status_url="${base_url}/v1/tasks/${child}"
        continue
      fi
      if [ "$next_stage" = "build_embedding_task" ]; then
        echo "[ERROR] parse succeeded without embedding_task_id" >&2
        return 1
      fi
      echo "[OK] ${label} success"
      return 0
    fi
    if [ "$state" = "FAILURE" ]; then
      echo "[ERROR] ${label} failed" >&2
      return 1
    fi

    sleep 1
  done

  echo "[ERROR] timeout waiting ${label}" >&2
  return 1
}
