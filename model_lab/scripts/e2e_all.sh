#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

source "${REPO_ROOT}/scripts/env.sh"
load_dotenv "${REPO_ROOT}/.env"
resolve_service_urls

TEST_FILE="${1:-./README.md}"
TOP_K="${TOP_K:-3}"
QUERY_TEXT="${QUERY_TEXT:-这份文档讲了什么？}"

if ! [[ "$TOP_K" =~ ^([1-9]|10)$ ]]; then
  echo "[ERROR] TOP_K must be an integer between 1 and 10" >&2
  exit 1
fi

if [ ! -f "$TEST_FILE" ]; then
  echo "[ERROR] file not found: $TEST_FILE" >&2
  exit 1
fi

mapfile -t AUTH_HEADERS < <(build_gateway_auth_headers)

section() {
  echo "============================================================"
  echo "$1"
}

section "[1/7] create e2e user"
USERNAME="e2e_$(date +%Y%m%d_%H%M%S)_$$"
USER_RESP="$(curl -fsS -X POST "${GATEWAY_BASE_URL}/v1/users" \
  "${AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d "{\"name\":\"${USERNAME}\"}")"
echo "$USER_RESP"
USER_ID="$(printf "%s" "$USER_RESP" | response_field id)"
echo "[INFO] user_id=${USER_ID}"

section "[2/7] upload document via gateway"
UPLOAD_RESP="$(curl -fsS -X POST "${GATEWAY_BASE_URL}/v1/documents" \
  "${AUTH_HEADERS[@]}" \
  -F "user_id=${USER_ID}" \
  -F "file=@${TEST_FILE}")"
echo "$UPLOAD_RESP"
DOC_ID="$(printf "%s" "$UPLOAD_RESP" | response_field doc_id)"
INGEST_TASK_ID="$(printf "%s" "$UPLOAD_RESP" | response_field task_id)"
echo "[INFO] doc_id=${DOC_ID}"
echo "[INFO] ingest_task_id=${INGEST_TASK_ID}"

section "[3/7] wait ingest"
poll_gateway_task "$GATEWAY_BASE_URL" "$INGEST_TASK_ID" "ingest" 90 "${AUTH_HEADERS[@]}"
verify_indexed_document "$DOC_ID" "$USER_ID" "${AUTH_HEADERS[@]}"

section "[4/7] create session"
SESSION_RESP="$(curl -fsS -X POST "${GATEWAY_BASE_URL}/v1/sessions" \
  "${AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d "{\"user_id\":${USER_ID},\"title\":\"E2E Session ${USERNAME}\"}")"
echo "$SESSION_RESP"
SESSION_ID="$(printf "%s" "$SESSION_RESP" | response_field session_id)"
echo "[INFO] session_id=${SESSION_ID}"

section "[5/7] submit chat"
CHAT_BODY="$(python3 -c '
import json, sys
print(json.dumps(dict(content=sys.argv[1], top_k=int(sys.argv[2]), doc_id=int(sys.argv[3]))))
' "$QUERY_TEXT" "$TOP_K" "$DOC_ID")"
CHAT_RESP="$(curl -fsS -X POST "${GATEWAY_BASE_URL}/v1/sessions/${SESSION_ID}/messages" \
  "${AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d "$CHAT_BODY")"
echo "$CHAT_RESP"
CHAT_TASK_ID="$(printf "%s" "$CHAT_RESP" | response_field task_id)"
echo "[INFO] chat_task_id=${CHAT_TASK_ID}"

section "[6/7] wait chat and inspect messages"
poll_gateway_task "$GATEWAY_BASE_URL" "$CHAT_TASK_ID" "chat" 90 "${AUTH_HEADERS[@]}"
MESSAGES_RESP="$(curl -fsS "${AUTH_HEADERS[@]}" "${GATEWAY_BASE_URL}/v1/sessions/${SESSION_ID}/messages")"
echo "$MESSAGES_RESP"

FIRST_CHUNK_ID="$(printf "%s" "$MESSAGES_RESP" | python3 -c '
import json, sys
payload = json.load(sys.stdin)
messages = (payload.get("data") or {}).get("items") or []
answers = [m for m in messages if m.get("role") == "assistant"]
if payload.get("code") != 0 or len(answers) != 1 or not (answers[0].get("content") or "").strip():
    raise SystemExit("expected exactly one saved assistant reply")
answer = answers[0]
citations = answer.get("citations") or []
doc_id = int(sys.argv[1])
if answer.get("status") != "SUCCESS" or not citations or any(c.get("doc_id") != doc_id for c in citations):
    raise SystemExit("answer incomplete or citations missing or outside uploaded document")
print(int(citations[0]["chunk_id"]))
' "$DOC_ID")"

echo "[INFO] run retrieval eval with relevant_chunk_id=${FIRST_CHUNK_ID}"
SEARCH_BODY="$(python3 -c '
import json, sys
body = json.loads(sys.argv[1])
body["query"] = body.pop("content")
body["relevant_chunk_ids"] = [int(sys.argv[2])]
print(json.dumps(body))
' "$CHAT_BODY" "$FIRST_CHUNK_ID")"
curl -fsS -X POST "${PYTHON_BASE_URL}/internal/search" \
  -H "Content-Type: application/json" \
  -d "$SEARCH_BODY" | python3 -c '
import json, sys
payload = json.load(sys.stdin)
hits = (payload.get("data") or {}).get("hits") or []
if payload.get("code") != 0 or not any(
        hit.get("doc_id") == int(sys.argv[1]) and hit.get("chunk_id") == int(sys.argv[2]) for hit in hits):
    raise SystemExit("retrieval did not return the cited chunk")
print("[OK] cited chunk found in the uploaded document")
' "$DOC_ID" "$FIRST_CHUNK_ID"

section "[7/7] monitor overview"
curl -fsS "${AUTH_HEADERS[@]}" "${GATEWAY_BASE_URL}/v1/monitor/overview" | python3 -c '
import json, sys
payload = json.load(sys.stdin)
overview = payload.get("data") or {}
if payload.get("code") != 0 or not all(
        isinstance(overview.get(key), dict) for key in ("system", "services", "throughput")):
    raise SystemExit("invalid monitor overview")
print("[OK] monitor overview received")
'
echo "[DONE] end-to-end flow succeeded"
