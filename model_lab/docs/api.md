# Model Lab 接口与联调

[文档索引](README.md) · [启动环境](environment.md) · [Agent 执行原理](agent.md)

工作台和外部客户端使用 C++ Gateway，默认地址为 `http://127.0.0.1:8080`。FastAPI 默认在 `http://127.0.0.1:8000` 提供 `/internal/*`，用于受信网络内的服务调用和调试。下文的命令都从 `model_lab/` 执行。

| 想做什么 | 调用入口 | 怎样确认完成 |
| --- | --- | --- |
| 建立知识库 | `POST /v1/documents` 或 `POST /v1/documents/web` | 解析、向量化任务均成功，文档 `index_status=indexed` |
| 限定文档，边生成边阅读 | `POST /v1/chat/stream` | 收到 `done`，从消息历史读取引用 |
| 限定文档，交给 Worker 后台回答 | `POST /v1/sessions/{session_id}/messages` | 任务 `SUCCESS`，按消息编号读取助手回答 |
| 需要模型自行选工具、一次取得答案 | `POST /v1/agent/chat` | JSON 中有 `run_id`、`message_id` 和 `answer` |
| 同步观察 Agent 步骤 | `POST /v1/agent/chat/stream` | `final` 提供答案与证据，`done` 结束传输 |

## 1. 连接与响应

普通接口的成功与错误均有 `code`、`message`、`data`。同时检查 HTTP 2xx 和数值 `code=0`，保留错误正文供排查。`data` 可能为 `null`，鉴权、限流等错误的 `code` 可以是字符串。

```json
{"code":0,"message":"ok","data":{"items":[]}}
```

- `GET /health` 并行探测 MySQL、Redis 和 Python 探测结果。`data.ok` 为总状态，子项含 `ok`、`error`。任一失败或 5 秒内未完成时返回 HTTP 503、`code=5000`。还应检查 Worker、模型和索引是否可用。
- `/v1/*` 经过 [GatewaySecurity](../application/gateway/src/common/GatewaySecurity.cc)。配置 `GATEWAY_API_KEYS` 时默认启用鉴权。优先读 `GATEWAY_API_KEY_HEADER` 指定的头，默认 `X-API-Key`，缺省时读 `Authorization: Bearer …`。健康检查和浏览器 `OPTIONS` 预检不要求密钥，预检返回 204。
- 默认使用 Redis 限流，60 秒内每 IP 120 次，能识别用户时每用户 60 次。`X-User-Id` 优先于密钥关联的调用方标识用于计数。以 `X-RateLimit-IP-` 或 `X-RateLimit-User-` 开头的 `Limit`、`Remaining`、`Reset` 分别给出限额、剩余量和重置时间戳（秒）。遇到 429 检查 `Retry-After`。
- 网关密钥允许调用接口。问答服务根据所选会话的 `user_id` 限定检索范围，独立文档、任务、会话及 Trace 接口仍需要接入层校验调用者与资源的关系。生产接入应保护内部端口和调试数据，不能把客户端传来的 ID 当作身份凭据。

## 2. 网关端点

以下表格中的返回字段均位于 JSON 的 `data` 内，流式响应单独说明。路径以 [GatewayRoutes.cc](../application/gateway/src/GatewayRoutes.cc) 为准。

### 用户和会话

| 方法和路径 | 输入 | 结果 |
| --- | --- | --- |
| `POST /v1/users` | `{"name":"reader"}`，去掉首尾空白，长度 1–64 | `id`、`name`、`created_at`。重名返回 409 / `4000` |
| `GET /v1/users/latest` | `limit` 默认 5，范围 1–50 | `items[]` 与 `count` |
| `GET /v1/users/{user_id}` | 正整数用户编号 | `id`、`name`、`created_at`。不存在返回 404 / `4006` |
| `POST /v1/sessions` | 正整数 `user_id`，可选 `title`，最多 255 字符，默认 `New Session` | `session_id`、`user_id`、`title`、`created_at` |
| `GET /v1/sessions` | 必填查询参数 `user_id`，`limit` 默认 50，范围 1–100 | `items[]` 按近期会话活动排序，含 `message_count` 和 `updated_at` |
| `GET /v1/sessions/{session_id}/messages` | 会话编号 | `session_id`、`items[]`。网关读取最近 100 条，按时间正序展示 |
| `POST /v1/sessions/{session_id}/messages` | `content` 和普通检索参数 | 创建用户消息并提交 `chat_generate`，返回 `message_id`、`task_id`、`db_task_id`、`state`、`status_url` |

历史消息包括 `message_id`、`session_id`、`role`、`content`、`status`、`meta`、`citations` 和时间。助手消息的 `citations[]` 包含 `citation_id`、`doc_id`、`chunk_id`、`chunk_index`、`score`、`snippet`、`created_at`。按保存顺序读取。Agent 消息可以用 `meta.agent_run_id` 关联运行记录。

### 文档和任务

| 方法和路径 | 输入 | 结果 |
| --- | --- | --- |
| `POST /v1/documents` | multipart 表单中恰好一个 `file`，正整数 `user_id` 默认 1 | `doc_id`、`filename` 和解析任务回执 |
| `POST /v1/documents/web` | JSON 中的 `url` 长 1–2048，`user_id` 默认 1 | 文档与解析任务回执，另有 `source_url`、`final_url`、`title` |
| `GET /v1/documents` | 可选 `user_id`、`status`、`limit`。默认 100 条，范围 1–1000 | `items[]` 含 `doc_id`、`filename`、`status`、`index_status`、`chunks`、`vectorized` 和错误信息 |
| `GET /v1/documents/{doc_id}` | 文档编号 | 文件名、所有者、MIME、大小、存储路径、状态、错误及时间 |
| `DELETE /v1/documents/{doc_id}` | 文档编号 | `deleted`、`deleted_files` 和各表删除计数。会移除文档以及相关引用、索引元数据和片段 |
| `GET /v1/tasks` | 可选 `state`、`limit`，默认 20 条，范围 1–100 | `items[]` 包括 `task_id`、`db_task_id`、`type`、`entity_type`、`entity_id`、`state`、`progress`、`meta`、`error` 和时间 |
| `GET /v1/tasks/{task_id}` | Celery 任务字符串编号 | `task_id`、`state`、`progress`、`meta`、`error`。这里不要传数据库整数主键 `db_task_id` |

文件支持 `.md`、`.txt`、`.json`、`.csv`、`.pdf`、`.docx`、`.xlsx`。网关先校验并保存文件，再写 MySQL、提交解析任务。同一用户重复上传相同内容可能收到 409。`MAX_DOCUMENT_SIZE_BYTES` 默认 100 MiB，Drogon 的 `GATEWAY_CLIENT_MAX_BODY_SIZE` 默认 `100M`，还要给 multipart 边界和表单字段留空间。网关与 Python 进程必须看到同一份上传文件。

[网页导入](../application/rag/modules/ingest/web_page_service.py)接收无内嵌凭据的公开 HTTP(S) URL，检查目标地址与每次重定向，最多跟随 5 次，单次请求超时参数 20 秒，正文下载上限 5 MiB。提取内容并保存成 Markdown 后进入相同的解析流程。它不会运行浏览器脚本或代用户登录。

`status=indexed` 按索引状态筛选。文档的 `status` 可能仍是 `uploaded`，界面就绪依据是 `index_status`。删除文档先处理关系数据，再清理向量和存储文件，跨存储步骤没有统一事务。向量清理异常会记日志，文件清理失败时关系记录可能已删除。

### 问答、运行记录与监控

| 方法和路径 | 输入 | 结果 |
| --- | --- | --- |
| `POST /v1/chat/stream` | `session_id`、首次 `content` 或已有 `user_message_id`，可带检索参数 | SSE。响应头 `X-User-Message-ID` 标识本轮用户消息 |
| `POST /v1/agent/chat` | `session_id`、`message`、可选 `trace_id` | `run_id`、`message_id`、`answer`、`citations`、`retrieval`、`routing` |
| `POST /v1/agent/chat/stream` | `session_id`、`message`、必填 `trace_id` | SSE。返回执行步骤、工具事件和最终结果 |
| `GET /v1/agent/runs/{run_id}` | 正整数运行编号 | `run` 含 `id`、`status`、`user_message_id`、`trace_id`、`input_json`、`output_json`、`meta_json`、计数、token 用量及错误 |
| `GET /v1/agent/runs/{run_id}/steps` | 正整数运行编号 | `run_id`、`steps[]`。每步的 `tool_calls[]` 含 `arguments_json`、`result_json`、`result_preview` 和 `latency_ms` |
| `GET /v1/monitor/overview` | 无参数 | `system`、`gpu`、`gpu_scope`、`services`、`queue`、`latency`、`rag`、`ingest`、`experience`、`cost`、`throughput`、`quality`、`samples`、`updated_at` |

**普通 Chat** 接受非空 `content`。`top_k` 是最终片段上限，网关默认 3，范围 1–10。可选正整数 `doc_id` 和 1–100 项的正整数数组 `doc_ids`。服务按单文档在前的顺序合并并去重。指定范围包含不存在或其他用户的文档时整次失败，不会放宽范围重试。省略范围时从会话所属用户下选取最多 1000 个已就绪、匹配当前 embedding 模型的索引。向量维度也必须一致。

**Agent** 接受非空 `message`，`trace_id` 最多 128 字符。流式请求必须传非空白 `trace_id`，每次新提问使用不同值。同步请求不要带 `Last-Event-ID`。两种 Agent 请求均不接收 `stream`、`top_k`、`doc_id` 或 `doc_ids`。按文档精确划定检索集合时选择普通 Chat。


## 3. 用 curl 建库并提交后台问答

在已启动 Gateway、Python、MySQL、Redis、Celery Worker 和模型服务的测试环境执行。需要 Bash 4+、curl、jq 和 Python 3。下列命令共用一个终端，会创建新数据并调用模型。先读 [scripts/env.sh](../scripts/env.sh)，`load_dotenv` 会在当前 Shell 执行本地配置，只加载可信文件。鉴权头取自 `GATEWAY_API_KEY` 或 `GATEWAY_API_KEYS` 第一项，无配置时数组为空。

```bash
source scripts/env.sh
load_dotenv .env
mapfile -t AUTH_HEADERS < <(build_gateway_auth_headers)
GATEWAY=${GATEWAY_BASE_URL:-http://127.0.0.1:8080}
JSON_ARGS=(-H 'Content-Type: application/json' "${AUTH_HEADERS[@]}")
curl -fsS "$GATEWAY/health" | jq -e '.code == 0 and .data.ok'

USER_ID=$(curl -fsS "${JSON_ARGS[@]}" "$GATEWAY/v1/users" \
  -d "{\"name\":\"reader-$(date +%s)-$$\"}" | jq -er '.data.id')
curl -fsS "${AUTH_HEADERS[@]}" "$GATEWAY/v1/users/$USER_ID" | jq '.data'
SESSION_ID=$(curl -fsS "${JSON_ARGS[@]}" "$GATEWAY/v1/sessions" \
  -d "{\"user_id\":$USER_ID,\"title\":\"读项目说明\"}" | jq -er '.data.session_id')
```

上传文件后等待两个任务。脚本内的 `poll_gateway_task` 每秒查询一次，自动跟随 `meta.embedding_task_id`，最后一个参数组用于每次请求的鉴权。下面两次任务提交使用 `curl -sS` 保留错误正文。收到错误时停止执行后续命令，用 `jq . <<<"$UPLOAD"` 或 `jq . <<<"$CHAT_JOB"` 查看原回执，按第 4 节排查。

```bash
UPLOAD=$(curl -sS "${AUTH_HEADERS[@]}" "$GATEWAY/v1/documents" \
  -F "file=@./README.md" -F "user_id=$USER_ID") &&
DOC_ID=$(jq -er '.data.doc_id' <<<"$UPLOAD") &&
PARSE_TASK=$(jq -er 'if .code==0 then .data.task_id else error(.message) end' <<<"$UPLOAD") &&
poll_gateway_task "$GATEWAY" "$PARSE_TASK" ingest 90 "${AUTH_HEADERS[@]}" &&
  curl -fsS "${AUTH_HEADERS[@]}" "$GATEWAY/v1/documents/$DOC_ID" |
  jq -e '.data | select(.index_status == "indexed")'
```

索引就绪后，把本次问答限定在上传的文件中。提交回执的 `message_id` 指用户问题，任务结果的 `meta.assistant_message_id` 指助手回答。

```bash
QUESTION=$(jq -nc --argjson doc "$DOC_ID" \
  '{content:"项目提供哪些训练和评估入口？",doc_ids:[$doc],top_k:3}')
CHAT_JOB=$(curl -sS "${JSON_ARGS[@]}" \
  "$GATEWAY/v1/sessions/$SESSION_ID/messages" -d "$QUESTION") &&
CHAT_TASK=$(jq -er 'if .code==0 then .data.task_id else error(.message) end' <<<"$CHAT_JOB") &&
poll_gateway_task "$GATEWAY" "$CHAT_TASK" chat 90 "${AUTH_HEADERS[@]}"
curl -fsS "${AUTH_HEADERS[@]}" "$GATEWAY/v1/sessions/$SESSION_ID/messages" |
  jq '.data.items[] | {message_id,role,status,content,citations}'
```

## 4. 任务状态与回执丢失

解析任务 `parse_document` 成功后，从 `meta.embedding_task_id` 取向量化任务编号。子任务 `build_embedding` 有独立进度。文档的 `index_status` 依次可见 `not_indexed`、`parsing`、`parsed`、`indexing`、`indexed`，失败时看 `failed` 和错误字段。任务轮询可见 `PENDING`、`STARTED`、`PROGRESS`、`SUCCESS`、`FAILURE`，短任务可能跳过中间的观测点。用 `meta.stage` 和 `error` 定位失败阶段。未知任务编号在 Celery 查询时也可能得到 `PENDING`。

文件上传和后台问答先保存文档或用户消息，再提交队列。[ErrorMapper.cc](../application/gateway/src/common/ErrorMapper.cc) 区分三种结果。网页导入由 Python 保存并投递，采用相同的清理原则。

| 上游提交结果 | 网关处理 | 客户端动作 |
| --- | --- | --- |
| HTTP 200、成功 JSON 且 `data.task_id` 由 1–128 个英文字母、数字、连字符或下划线组成 | 补齐 `status_url=/v1/tasks/{task_id}` | 保存任务编号，轮询该地址 |
| 参数或资源校验明确拒绝，或创建任务记录失败且尚未调用队列（HTTP 500 / `5007`，业务编号一致） | 文件上传尝试删除刚创建的记录和文件，返回 `rolled_back`。后台问答尝试将仍处于 `PENDING` 的消息标为 `FAILURE` | 核对回滚标记、消息和任务状态后再决定是否重提 |
| 队列调用抛错、超时、连接中断、无效回执或无法确认是否投递，包括仅有 `5003` 的错误 | HTTP 502 / `502`，`message` 含 `submission unconfirmed`。保留文件与 `data.doc_id`（`rolled_back=false`）或 `data.message_id`。能核实归属时同时返回 `data.task_id` | 先按原编号查任务、文档或历史消息。不要自动重试或删除原件 |

例如 `{"code":502,"message":"ingest submission unconfirmed; check the task list","data":{"doc_id":7,"rolled_back":false,"task_id":"task-7"}}`。先查 `GET /v1/tasks/task-7`。网关与 Python 之间若完全丢失响应，可能没有任务编号。网页导入还可能没有文档编号，此时按用户查文档列表。

```bash
curl -fsS "${AUTH_HEADERS[@]}" "$GATEWAY/v1/tasks?limit=100" |
  jq --argjson doc "$DOC_ID" --argjson session "$SESSION_ID" '
    .data.items[] | select((.entity_type=="document" and .entity_id==$doc)
      or (.entity_type=="session" and .entity_id==$session))
    | {task_id,type,entity_id,state,user_message_id:.meta.user_message_id,error}'
```

解析、向量化、索引重建和后台问答在发布时关闭自动重试。发布异常只尝试给仍处于 `PENDING` 的任务写入 `meta.stage=submission_unconfirmed`，保留已认领任务和向量作业的进度。若诊断写入也失败，标记可能缺失。解析任务在投递向量化前就保存 `meta.embedding_task_id`。投递回执丢失时父任务可能停在 `PROGRESS`、`meta.stage=embedding_submitting`，此时直接查子任务和文档索引。

`PENDING` 可能长期持续。超过列表窗口时从内网按实体查询任务，并让运维按原任务编号核对队列待处理记录、Worker 已接收及执行记录和日志。仅凭等待超时无法判定未送达。确认原任务没有入队、执行或延迟重投后，才由运维手动恢复一次。已有文件用原 `doc_id` 调用 `POST /internal/jobs/ingest`，已有片段仅缺向量时调用 `POST /internal/lancedb/documents/{doc_id}/rebuild`，仍为 `PENDING` 的用户消息用原会话、`user_message_id` 和检索参数调用 `POST /internal/jobs/chat`。记录新任务编号。无法确认时保留原记录并继续核对。

普通问答通过条件更新认领用户消息，`PENDING → PROCESSING` 只有一次能成功。Agent 直接写入 `PROCESSING`。两者都将用户消息的 `SUCCESS` 状态、助手回答和引用在同一个事务提交，再发送成功终帧。处理异常时尝试将 `PROCESSING` 改为 `FAILURE`。同一已成功的后台任务重复投递时返回原结果。

## 5. SSE 与断线续传

### 普通问答

使用持久 HTTP/1.1 连接，代理到 Gateway 的这一跳也要满足该条件。`Connection: close` 或其他 HTTP 版本会在分配槽位和写消息前被拒绝。客户端使用 `POST` 和 JSON，浏览器用 `fetch` 读取响应体，curl 的 `-N` 关闭输出缓冲。先检查 HTTP 状态与 `Content-Type`，只有 `text/event-stream` 才按事件解析。

```bash
SSE_ARGS=(--http1.1 -N -sS -H 'Accept: text/event-stream' "${JSON_ARGS[@]}")
CHAT_HEADER=$(mktemp)
CHAT_REQUEST=$(jq -nc --argjson sid "$SESSION_ID" --argjson doc "$DOC_ID" \
  '{session_id:$sid,content:"如何启动项目？",doc_ids:[$doc],top_k:3}')
curl "${SSE_ARGS[@]}" -D "$CHAT_HEADER" "$GATEWAY/v1/chat/stream" -d "$CHAT_REQUEST"
USER_MESSAGE_ID=$(awk 'tolower($1)=="x-user-message-id:" {gsub(/\r/,"",$2); print $2}' "$CHAT_HEADER")
```

需要重连时保留原始 `session_id`、`doc_id`、`doc_ids` 的顺序和 `top_k`。改用响应头中的用户消息编号，移除 `content`。发送 `Last-Event-ID` 后只会收到严格大于该编号的事件。下例用 0 演示回放全部业务事件，实际重连时填最后一个完整处理的编号。

```bash
LAST_ID=0
CHAT_RESUME=$(jq -c --argjson mid "$USER_MESSAGE_ID" \
  'del(.content) | .user_message_id=$mid' <<<"$CHAT_REQUEST")
curl "${SSE_ARGS[@]}" -H "Last-Event-ID: $LAST_ID" \
  "$GATEWAY/v1/chat/stream" -d "$CHAT_RESUME"
```

### Agent 问答

首次请求由调用方生成唯一的 `trace_id`。重连时发送完全相同的请求体，包括原始问题。第二次 curl 调用演示从缓存回放。

```bash
TRACE_ID=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
AGENT_REQUEST=$(jq -nc --argjson sid "$SESSION_ID" --arg trace "$TRACE_ID" \
  '{session_id:$sid,trace_id:$trace,message:"根据项目文档总结部署步骤。"}')
curl "${SSE_ARGS[@]}" "$GATEWAY/v1/agent/chat/stream" -d "$AGENT_REQUEST"
curl "${SSE_ARGS[@]}" -H 'Last-Event-ID: 0' \
  "$GATEWAY/v1/agent/chat/stream" -d "$AGENT_REQUEST"
```

### 帧格式与消费顺序

每帧以空行结束。`id` 严格递增，并写入 JSON 的 `event_id`。用 `data.type` 分派，即使没有 `event:` 行也能识别。下例为省略部分元数据的普通回答。

```text
id: 0
event: gateway_metrics
data: {"type":"gateway_metrics","event_id":0,"ttft_ms":32}

id: 1
data: {"type":"delta","event_id":1,"index":1,"delta":"先配置模型。"}

id: 2
data: {"type":"done","event_id":2,"message":"stream finished","meta":{"assistant_message_id":42,"citation_count":1}}

```

| `type` | 来源与处理 |
| --- | --- |
| `gateway_metrics` | 默认启用 `GATEWAY_SSE_EMIT_GATEWAY_METRICS`，无续传头时网关可先发编号 0。`ttft_ms` 计至 Python 首个响应体字节，可能是步骤或心跳。测量答案首字延迟请另外记录首次非空 `delta` |
| `agent_step` | 仅 Agent。记录 `step_id`、`step_index`、`status`、`decision`。模型步骤完成时可能带 `latency_ms` |
| `tool_call`、`tool_result` | 仅 Agent。按 `tool_call_id` 匹配发起与返回，终态 `SUCCESS` 或 `FAILED`。工具失败后仍可能继续回答 |
| `delta` | 按序追加 `delta` 文本。普通问答可有多次，Agent 当前在保存后将非空答案整段发出一次。`index` 仅用于文本分片 |
| `final` | 仅 Agent。含 `answer`、`run_id`、`message_id`、`citations`、`retrieval`、`routing`、`steps_used` 和 `e2e_latency_ms`。用 `answer` 校正整段文本，避免重复追加 |
| `done` | 唯一成功终帧。`meta.assistant_message_id` 指已保存的回答，Agent 另有 `meta.run_id`。普通问答还可读取 `doc_ids`、`citation_count`、`retrieval_ms`、`rerank_ms`、`ttft_ms`、`e2e_latency_ms`、`context_mode`、`answer_source` 和 token 用量 |
| `error` | 失败终帧。记录 `code`、`message` 及可选的 `data`、`upstream_http_status`。停止消费并核对历史，不自动重发问题 |

[网关中继](../application/gateway/src/clients/SseRelay.cc) 会拼接跨包 CRLF、多行 `data`，仅转发完整帧。丢失或倒退的编号、编号与 `event_id` 不匹配、数据无法解析、上游无终帧结束，都会触发错误处理。等待新事件时 Python 每约 15 秒可发 `: keep-alive` 注释，心跳不推进游标。

### 重连和失效

- 普通 Chat 缓存键为 `(session_id, user_message_id, doc_id, doc_ids, top_k)`，Agent 为 `(session_id, trace_id)` 并校验原文。缓存有效时，使用相同键但不传续传头会从头回放。普通 Chat 再次只传 `content` 会新建用户消息。
- 客户端断开只移除订阅。普通问答在独立线程继续生成，Agent 在独立 asyncio 任务内继续执行。两个模块在单个 Python 进程中各保留最多 128 条已完成流，完成后最多保留 15 分钟，按新请求清理。活动流不参与淘汰。跨进程无共享缓存，多进程部署需让同一流回到同一实例。
- `Last-Event-ID` 使用非负十进制整数，Python 限 19 位。游标等于活动流最新编号时等待下一帧。超过当前最新编号或指向已完成的终帧时返回 `stream resume cursor is past the available events`。
- 带续传头但找不到对应状态时返回 `stream resume state expired`，不会启动生成。同一个 `trace_id` 关联不同问题时报 `trace_id belongs to a different request`。普通 Chat 在缓存期换检索参数、无头重提同一消息会报参数冲突，带头则找不到原缓存。缓存失效后数据库仍会拒绝重复处理已认领的普通消息。Agent 无头重提可能触发新运行，同步接口的 `trace_id` 也只用于关联。
- [前端读取器](../application/frontend/src/services/chatService.ts) 按 UTF-8 解码完整帧，断线丢弃半帧。只有已取得游标且普通问答已拿到消息编号，才会在无终帧中断时自动重连，最多 3 次，分别等待 250、500、750 毫秒。HTTP 错误、协议错误和 `error` 终帧不触发自动重试。最终失败时刷新会话历史核对结果。

## 6. 错误定位

| 现象 | 检查与处理 |
| --- | --- |
| HTTP 400、422 | 先看 `message` 和 `data.errors[]` 中的 `loc`、`msg`、`type`。FastAPI 参数校验返回 422 / `4000`，网关流式校验可能返回 400 / `4001` 或 `4002` |
| HTTP 401 / `UNAUTHORIZED` | 检查密钥是否配置、头名及代理是否透传。不要在浏览器构建产物中硬编码密钥 |
| HTTP 404、409 | 确认资源编号、用户归属和索引状态。Python 的 `4001`、`4002`、`4003`、`4004`、`4006` 分别关联会话、消息、文档、索引、用户。结合 HTTP 状态和接口定位，同一数字在不同层含义可能不同 |
| HTTP 429 / `RATE_LIMITED` 或 503 / `RATE_LIMIT_UNAVAILABLE` | 前者检查限流头和 `Retry-After`，后者查 Redis 与限流失败策略 |
| HTTP 429 / `4290` | `GATEWAY_MAX_STREAMS` 默认每进程 64，普通与 Agent 流共用。等待 `Retry-After: 1` 再订阅，检查代理是否及时释放连接 |
| HTTP 502 | 先判断是否属于第 4 节回执未知。其他情况核对内部服务地址、返回类型和日志 |
| SSE `error` 的 `code=6004` | 读错误消息区分生成失败、续传过期和游标错误。核对会话历史，必要时用新编号发起新问题 |
| SSE `UPSTREAM_HTTP_ERROR`、`UPSTREAM_STREAM_ERROR`、`GATEWAY_STREAM_WORKER_UNAVAILABLE` | 响应流打开后网关补发的终帧。检查上游 HTTP 状态、帧格式、超时或工作线程。该帧未写入 Python 事件缓存 |

## 7. 内网接口和实现入口

[FastAPI 入口](../application/rag/main.py) 统一注册错误处理和[路由](../application/rag/api/v1/routers/)。`GET /openapi.json` 可检查当前部署的请求模型。下表中的内网调用跳过网关鉴权与限流，运维类操作仅适用于受信环境。

| 方法和路径 | 和网关调用的关系 |
| --- | --- |
| `GET /internal/health` | 单独检查 Python 服务 |
| `POST /internal/users`、`GET /internal/users/latest`、`GET /internal/users/{user_id}` | 用户创建、列表和查询 |
| `POST /internal/sessions`、`GET /internal/sessions`、`GET /internal/sessions/{session_id}/messages` | 会话与消息读取，内网消息列表支持 `limit=1–500`，默认 100 |
| `POST /internal/sessions/{session_id}/messages` | 仅写消息，输入 `role`、`content`、`status`，默认 `SUCCESS`。为普通问答预建用户消息必须显式设置 `role=user`、`status=PENDING` |
| `POST /internal/sessions/{session_id}/messages/{message_id}/status` | 手动更新用户消息仅可保持原状态或从 `PENDING` 变为 `FAILURE` |
| `POST /internal/jobs/chat`、`POST /internal/chat/stream` | 使用 `session_id`、`user_message_id` 和普通检索参数。用户消息必须已创建 |
| `POST /internal/agent/chat`、`POST /internal/agent/chat/stream`、`GET /internal/agent/runs/{run_id}`、`GET /internal/agent/runs/{run_id}/steps` | 与网关 Agent 同构，续传传递 `Last-Event-ID` |
| `POST /internal/documents/upload`、`POST /internal/documents/web` | 只保存文件或网页。继续提交 `POST /internal/jobs/ingest`，传入 `doc_id` |
| `POST /internal/documents/web/ingest` | 网关网页入口转发到此，保存并提交解析任务 |
| `GET /internal/documents`、`GET /internal/documents/{doc_id}`、`DELETE /internal/documents/{doc_id}` | 文档列表、详情与删除 |
| `GET /internal/tasks`、`GET /internal/tasks/{task_id}`、`GET /internal/entity/{entity_type}/{entity_id}` | 列表、详情、按实体查任务，实体列表支持 `limit=1–100`，默认 20 |
| `POST /internal/jobs/ping`、`GET /internal/monitor/overview` | 前者向队列提交 `seconds=1–60` 的探测任务，后者读取监控概览 |
| `POST /internal/search` | 查询 `query`，可传 `user_id`、`doc_id`、`doc_ids`、`top_k`（1–100，默认随 `RETRIEVAL_RERANK_TOP_K`，初始 5）。省略用户和文档可能查到全库，联调应显式指定范围 |
| `GET /internal/lancedb/status`、`GET /internal/lancedb/capacity` | 可按 `doc_id` 查状态，容量采样 `document_sample_limit` 默认 20，范围 1–1000 |
| `POST /internal/lancedb/documents/{doc_id}/rebuild`、`POST /internal/lancedb/orphans/cleanup` | 单文档重建、孤立向量清理。清理默认 `dry_run=true`、`limit=100000`，先核查预览 |
| `POST /internal/lancedb/backup`、`POST /internal/lancedb/restore` | 备份可传 `backup_dir` 和 `label`，恢复需 `backup_path`，默认 `overwrite=false`。先核对目标目录和 MySQL 数据一致性 |

**向量库恢复。** 在维护窗口停止冲突读写，使用可信的独立备份目录。备份覆盖整个 LanceDB 目录，MySQL 和原始文件需要单独备份。恢复源和目标不得相同或互相嵌套。服务先复制到目标同级的临时目录，拒绝零字节副本和目录内的符号链接。覆盖已有非空库需显式设置 `overwrite=true`，原库另存到 `pre_restore_backup_path`，同名副本冲突时返回 409。恢复后按文档检查 `/internal/lancedb/status` 并试查已知片段。文件复制成功不保证模型、片段和向量版本匹配。

单独检查召回时，向 `/internal/search` 提供人工标注的 `relevant_chunk_ids`（正整数）或单文档的 `relevant_chunk_indexes`（从 0 开始），可在 `data.metrics` 中查看 `recall_at_k`、`mrr`、`ndcg`。未提供相关性标注时，检查 `hits` 的文本、排名、分数和各阶段耗时，不把相似度当作正确率。

```bash
PYTHON_API=${PYTHON_BASE_URL:-http://127.0.0.1:8000}
curl -fsS -H 'Content-Type: application/json' "$PYTHON_API/internal/search" \
  -d "$(jq -nc --argjson user "$USER_ID" --argjson doc "$DOC_ID" \
    '{user_id:$user,doc_id:$doc,query:"如何启动项目？",top_k:3}')" |
  jq '.data | {doc_ids,hits:[.hits[] | {chunk_index,score,snippet}],metrics}'
```

排查普通问答时，从[流式请求校验](../application/gateway/src/handlers/StreamChatHandler.cc)跟到[订阅与缓存](../application/rag/modules/chat/resumable_stream.py)、[生成](../application/rag/modules/chat/streaming_service.py)和[事务保存](../application/rag/modules/chat/repo.py)。Agent 的决策、工具与 Trace 见 [Agent 执行原理](agent.md)。
