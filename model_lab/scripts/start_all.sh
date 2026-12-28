#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_DIR="${REPO_ROOT}/.run"
LOG_DIR="${REPO_ROOT}/logs"

cd "$REPO_ROOT"

source "${REPO_ROOT}/scripts/env.sh"
load_dotenv "${REPO_ROOT}/.env"
resolve_service_urls

GATEWAY_BUILD_DIR="${GATEWAY_BUILD_DIR:-${REPO_ROOT}/build/gateway}"
if [[ "$GATEWAY_BUILD_DIR" != /* ]]; then
  GATEWAY_BUILD_DIR="${REPO_ROOT}/${GATEWAY_BUILD_DIR}"
fi
export GATEWAY_BUILD_DIR

mkdir -p "$RUN_DIR" "$LOG_DIR"

START_FRONTEND="${START_FRONTEND:-false}"
START_GATEWAY="${START_GATEWAY:-true}"
START_INIT_DB="${START_INIT_DB:-false}"
START_WAIT_SECONDS="${START_WAIT_SECONDS:-20}"
STOP_WAIT_SECONDS="${STOP_WAIT_SECONDS:-8}"
LOG_LINES="${LOG_LINES:-80}"
FOLLOW_LOGS="${FOLLOW_LOGS:-false}"

usage() {
  cat <<'EOF'
Usage:
  bash scripts/start_all.sh [start|stop|restart|status|logs] [all|api|worker|gateway|frontend]
  bash scripts/start_all.sh e2e [test-file]

Examples:
  START_FRONTEND=true bash scripts/start_all.sh start
  bash scripts/start_all.sh restart api
  bash scripts/start_all.sh status
  bash scripts/start_all.sh logs gateway

Environment:
  START_FRONTEND=true   include Vite in the all target
  START_GATEWAY=false  omit Gateway from the all target
  START_INIT_DB=true    initialize MySQL before starting all
  FRONTEND_PORT=5173    Vite listen port
  LOG_LINES=80          lines printed by logs
  FOLLOW_LOGS=true      follow logs after printing existing lines
EOF
}

pid_file_for() {
  printf '%s' "${RUN_DIR}/$1.pid"
}

log_file_for() {
  printf '%s' "${LOG_DIR}/$1.log"
}

# Return 1 for a departed process, 2 when its identity cannot be verified.
process_record() {
  local name="$1" pid="$2" stat boot
  local -a fields
  [[ "$pid" =~ ^[1-9][0-9]*$ && "$pid" != 1 ]] || return 2
  [[ -d "/proc/$pid" ]] || return 1
  [[ -O "/proc/$pid/stat" ]] || return 2
  stat="$(<"/proc/$pid/stat")" || return 2
  # The parenthesized command can contain spaces and ')'. Fields start at state (3).
  read -r -a fields <<< "${stat##*) }"
  [[ ${#fields[@]} -ge 20 && ${fields[19]} =~ ^[0-9]+$ ]] || return 2
  [[ ${fields[0]} != Z && ${fields[0]} != X ]] || return 1
  # The child may not have completed setsid yet when we first capture its birth time.
  if [[ "${3:-}" != spawning ]]; then
    [[ ${fields[2]} == "$pid" && ${fields[3]} == "$pid" ]] || return 2
  fi
  boot="$(</proc/sys/kernel/random/boot_id)" || return 2
  [[ -n "$boot" ]] || return 2
  printf '%s %s %s %s %s' "$pid" "$name" "$boot" "${fields[19]}" "$REPO_ROOT"
}

service_record() {
  local name="$1" file saved current
  file="$(pid_file_for "$name")"
  [[ -f "$file" ]] || return 1
  saved="$(<"$file")" || return 2
  if current="$(process_record "$name" "${saved%% *}")"; then
    if [[ "$current" == "$saved" ]]; then
      printf '%s' "$saved"
      return 0
    fi
  elif [[ $? == 1 ]]; then
    return 1
  fi
  echo "[WARN] ${name} has an unverified process record; check ${file} before managing it" >&2
  return 2
}

start_service() {
  local name="$1"
  shift

  local pid_file log_file pid record
  pid_file="$(pid_file_for "$name")"
  log_file="$(log_file_for "$name")"

  echo "[START] ${name} -> ${log_file}"
  setsid "$@" 9>&- >"$log_file" 2>&1 < /dev/null &
  pid="$!"
  if ! record="$(process_record "$name" "$pid" spawning)"; then
    echo "[ERROR] cannot identify ${name} pid=${pid}; check ${log_file}" >&2
    return 1
  fi
  printf '%s\n' "$record" >"$pid_file"

  for _ in $(seq 1 10); do
    sleep 0.1
    if [[ "$(process_record "$name" "$pid")" != "$record" ]]; then
      echo "[ERROR] ${name} exited during startup; last log lines:" >&2
      tail -n 20 "$log_file" >&2 || true
      rm -f "$pid_file"
      return 1
    fi
  done

  echo "[OK] ${name} running pid=${pid}"
}

stop_service() {
  local name="$1"
  local pid_file pid record
  pid_file="$(pid_file_for "$name")"

  if record="$(service_record "$name")"; then
    pid="${record%% *}"
  elif [[ $? == 1 ]]; then
    rm -f "$pid_file"
    echo "[SKIP] ${name} not running"
    return 0
  else
    return 1
  fi

  echo "[STOP] ${name} pid=${pid}"
  [[ "$(process_record "$name" "$pid")" == "$record" ]] || return 1
  kill -TERM -- "-${pid}"

  for _ in $(seq 1 "$STOP_WAIT_SECONDS"); do
    [[ "$(process_record "$name" "$pid")" == "$record" ]] || break
    sleep 1
  done

  if [[ "$(process_record "$name" "$pid")" == "$record" ]]; then
    echo "[WARN] ${name} did not stop in ${STOP_WAIT_SECONDS}s; sending KILL" >&2
    kill -KILL -- "-${pid}"
  fi
  rm -f "$pid_file"
  echo "[OK] ${name} stopped"
}

wait_for_http() {
  local name="$1"
  local url="$2"

  if ! command -v curl >/dev/null 2>&1; then
    echo "[WARN] curl unavailable; cannot verify ${name} readiness" >&2
    return 0
  fi

  for _ in $(seq 1 "$START_WAIT_SECONDS"); do
    local code
    code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 1 "$url" 2>/dev/null || true)"
    if [[ "$code" == 2[0-9][0-9] ]]; then
      echo "[OK] ${name} ready (${code}) ${url}"
      return 0
    fi
    sleep 1
  done

  echo "[ERROR] ${name} was not ready after ${START_WAIT_SECONDS} checks (HTTP ${code:-000}): ${url}" >&2
  return 1
}

http_status() {
  local url="$1"
  if ! command -v curl >/dev/null 2>&1; then
    printf '%s' "curl unavailable"
    return
  fi

  local code
  code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 2 "$url" 2>/dev/null || true)"
  case "$code" in
    2??) printf 'HTTP %s' "$code" ;;
    000|"") printf '%s' "unreachable" ;;
    *) printf 'HTTP %s (degraded)' "$code" ;;
  esac
}

status_service() {
  local name="$1" record
  local health_url="${2:-}"
  if record="$(service_record "$name")"; then
    printf '[OK] %-8s pid=%s' "$name" "${record%% *}"
    if [ -n "$health_url" ]; then
      printf ' health=%s' "$(http_status "$health_url")"
    fi
    printf '\n'
  elif [[ $? == 1 ]]; then
    printf '[--] %-8s stopped\n' "$name"
  else
    printf '[??] %-8s unverified\n' "$name"
  fi
}

ensure_gateway_binary() {
  if [ -x "${GATEWAY_BUILD_DIR}/cpp_gateway" ]; then
    return 0
  fi

  configure_vcpkg_defaults

  if ! command -v cmake >/dev/null 2>&1; then
    echo "[ERROR] Gateway binary is missing and cmake is unavailable" >&2
    return 1
  fi

  echo "[BUILD] cpp_gateway"
  local cmake_args=()
  if [ -n "${CMAKE_TOOLCHAIN_FILE:-}" ]; then
    cmake_args+=("-DCMAKE_TOOLCHAIN_FILE=${CMAKE_TOOLCHAIN_FILE}")
  fi
  if [ -n "${Drogon_DIR:-}" ]; then
    cmake_args+=("-DDrogon_DIR=${Drogon_DIR}")
  fi
  cmake -S application/gateway -B "$GATEWAY_BUILD_DIR" \
    -DCMAKE_BUILD_TYPE="${CMAKE_BUILD_TYPE:-Debug}" \
    "${cmake_args[@]}"
  cmake --build "$GATEWAY_BUILD_DIR" -j "${BUILD_JOBS:-4}"
}

start_named() {
  local record
  if record="$(service_record "$1")"; then
    echo "[SKIP] $1 already running pid=${record%% *}"
    return 0
  elif [[ $? != 1 ]]; then
    return 1
  fi
  case "$1" in
    api)
      start_service api bash scripts/start_api.sh
      if ! wait_for_http api "${PYTHON_BASE_URL}/openapi.json"; then
        stop_service api
        return 1
      fi
      ;;
    worker)
      start_service worker bash scripts/start_worker.sh
      ;;
    gateway)
      ensure_gateway_binary
      start_service gateway bash application/gateway/scripts/start_gateway.sh
      if ! wait_for_http gateway "${GATEWAY_BASE_URL}/health"; then
        stop_service gateway
        return 1
      fi
      ;;
    frontend)
      if ! command -v npm >/dev/null 2>&1; then
        echo "[ERROR] npm is required to start the frontend" >&2
        return 1
      fi
      if [ ! -d "${REPO_ROOT}/application/frontend/node_modules" ]; then
        echo "[ERROR] frontend dependencies are missing; run: cd application/frontend && npm install" >&2
        return 1
      fi
      VITE_GATEWAY_KEY_HEADER="${GATEWAY_API_KEY_HEADER:-X-API-Key}" \
      VITE_PROXY_TARGET="${VITE_PROXY_TARGET:-$GATEWAY_BASE_URL}" \
        start_service frontend npm --prefix application/frontend run dev -- \
          --host "${FRONTEND_HOST:-127.0.0.1}" --port "${FRONTEND_PORT:-5173}" --strictPort
      if ! wait_for_http frontend "${FRONTEND_BASE_URL}/"; then
        stop_service frontend
        return 1
      fi
      ;;
  esac
}

start_target() {
  local target="$1"
  if [ "$target" != "all" ]; then
    start_named "$target"
    return
  fi

  if is_true "$START_INIT_DB"; then
    bash scripts/init_db.sh
  fi

  start_named api
  start_named worker
  if is_true "$START_GATEWAY"; then
    start_named gateway
  fi
  if is_true "$START_FRONTEND"; then
    start_named frontend
  fi
}

stop_target() {
  local target="$1"
  if [ "$target" != "all" ]; then
    stop_service "$target"
    return
  fi

  stop_service frontend
  stop_service gateway
  stop_service worker
  stop_service api
}

status_target() {
  case "$1" in
    all)
      status_service api "${PYTHON_BASE_URL}/internal/health"
      status_service worker
      status_service gateway "${GATEWAY_BASE_URL}/health"
      status_service frontend "${FRONTEND_BASE_URL}/"
      ;;
    api) status_service api "${PYTHON_BASE_URL}/internal/health" ;;
    worker) status_service worker ;;
    gateway) status_service gateway "${GATEWAY_BASE_URL}/health" ;;
    frontend) status_service frontend "${FRONTEND_BASE_URL}/" ;;
  esac
}

show_logs() {
  local target="$1"
  local files=()

  if [ "$target" = "all" ]; then
    local service
    for service in api worker gateway frontend; do
      if [ -f "$(log_file_for "$service")" ]; then
        files+=("$(log_file_for "$service")")
      fi
    done
  else
    files+=("$(log_file_for "$target")")
  fi

  if [ "${#files[@]}" -eq 0 ]; then
    echo "[INFO] no service logs found in ${LOG_DIR}"
    return 0
  fi

  tail -n "$LOG_LINES" "${files[@]}"
  if is_true "$FOLLOW_LOGS"; then
    tail -n 0 -f "${files[@]}"
  fi
}

print_endpoints() {
  echo "[DONE] stack command completed"
  echo "       Workbench: ${FRONTEND_BASE_URL}"
  echo "       Gateway:   ${GATEWAY_BASE_URL}/health"
  echo "       FastAPI:   ${PYTHON_BASE_URL}/internal/health"
  echo "       Logs:      bash scripts/start_all.sh logs"
}

ACTION="${1:-start}"
shift || true

if [ "$ACTION" = "e2e" ]; then
  exec bash scripts/e2e_all.sh "$@"
fi

TARGET="${1:-all}"
if [ "$#" -gt 0 ]; then
  shift
fi

if [ "$#" -gt 0 ]; then
  usage >&2
  exit 2
fi

case "$TARGET" in
  all|api|worker|gateway|frontend) ;;
  *)
    echo "[ERROR] unknown target: ${TARGET}" >&2
    usage >&2
    exit 2
    ;;
esac

case "$ACTION" in
  start|stop|restart)
    # Serialize record changes. Services close this descriptor before exec.
    command -v flock >/dev/null || { echo "[ERROR] flock is required to manage services" >&2; exit 1; }
    exec 9>"${RUN_DIR}/manager.lock"
    flock -n 9 || { echo "[ERROR] another stack operation is in progress" >&2; exit 1; }
    [[ -r /proc/self/stat && -r /proc/sys/kernel/random/boot_id ]] || {
      echo "[ERROR] Linux procfs is required to verify service processes" >&2
      exit 1
    }
    ;;
esac

case "$ACTION" in
  start)
    start_target "$TARGET"
    print_endpoints
    ;;
  stop)
    stop_target "$TARGET"
    ;;
  restart)
    stop_target "$TARGET"
    start_target "$TARGET"
    print_endpoints
    ;;
  status)
    status_target "$TARGET"
    ;;
  logs)
    show_logs "$TARGET"
    ;;
  help|-h|--help)
    usage
    ;;
  *)
    echo "[ERROR] unknown action: ${ACTION}" >&2
    usage >&2
    exit 2
    ;;
esac
