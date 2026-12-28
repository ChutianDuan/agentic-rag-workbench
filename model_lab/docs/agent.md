# Agent 如何决定检索、调用工具并保存证据

[文档索引](README.md) · [启动环境](environment.md) · [模型部署](model_deployment.md) · [接口与续传](api.md)

从工作台问一句“根据项目文档总结部署步骤”，可以沿四条记录复核这次回答。`routing` 解释为什么需要检索，`agent_steps` 描述模型或后端做了什么决定，`agent_tool_calls` 保存实际取得的片段，消息历史记录最终提交的答案和引用。

## 1. 选对问答方式

| 工作台模式 | 执行路径 | 适用场景 |
| --- | --- | --- |
| Agent | 前置意图路由 → 受限工具循环 → 保存答案与证据 | 需要判断是否检索、查询可用文档、追问历史引用或补充证据 |
| 检索问答 | 普通 Chat 检索指定范围 → 组装上下文 → 实时发送文本 | 只在选定文档中找答案、观察首字延迟 |
| 异步任务 | 提交 `chat_generate` → Celery Worker 检索并回答 → 按任务编号查询 | 允许稍后获取结果，或定位排队、检索、生成和保存耗时 |

Agent 在 FastAPI 进程中执行本轮回答，JSON 与 SSE 复用同一业务入口。文档入库、后台问答和记忆更新使用 Celery。工作台选择 Agent 时发送 SSE，也可通过 `POST /v1/agent/chat` 一次获取 JSON。两者都需要支持 OpenAI 兼容工具调用的回答模型。

### 在工作台观察一次执行

1. 按[环境配置](environment.md)初始化测试库、配置模型，从 `model_lab/` 运行 `START_FRONTEND=true bash scripts/start_all.sh start`。用 `bash scripts/start_all.sh status` 检查服务，在默认前端地址 `http://127.0.0.1:5173` 打开工作台。
2. 进入“工作台设置”创建或选择用户。在“文档库”导入一份文件，例如 `README.md`，也可以导入可公开抓取的网页。确认解析和向量化都成功，`index_status=indexed` 后再测试检索。
3. 回到“知识问答”，选择最近会话或“新建会话”。新会话在首次发送时创建，标题取问题合并空白后的前 30 个字符。按 Enter 发送，Shift + Enter 换行。
4. 在 Agent 模式先问“你好！”，再问“当前知识库有哪些文档？”，最后问“根据项目文档总结部署步骤”。观察前两问和最后一问的检索权限、工具记录和引用区别。无文档时也可与 Agent 对话。
5. 展开“引用原文”，核实文件名、片段与回答是否相符。界面片段序号从 1 开始，接口 `chunk_index` 从 0 开始。切换到检索问答，在相同资料上复问最后一个问题，比较命中和耗时。

[会话控制器](../application/frontend/src/hooks/useConversation.ts)维护最近 50 个会话，调用[输入组件](../application/frontend/src/components/workspace/ChatInputBar.tsx)所选的模式。普通问答可选全部就绪文档或单份文档、Top 1–10，接口还可用 `doc_ids` 指定多份文档。Agent 的工具根据会话所属用户查询，不接受这些范围参数。在问题里写文档标题有助于改进查询，但无法严格限定文档集合。

## 2. 一次请求经过的模块

```mermaid
flowchart TD
  UI["工作台或 curl"] --> GW["Gateway · 校验、鉴权、限流"]
  GW --> API["FastAPI · agent_router"]
  API -->|JSON| TURN["run_agent_turn · 写入用户问题"]
  API -->|SSE| SUB["订阅或创建独立任务"]
  SUB -->|仅首次生成| TURN
  TURN --> MEM["加载会话记忆与所属用户"]
  MEM --> ROUTE["规则或轻量分类模型"]
  ROUTE --> RUN["创建 Trace · 限定本轮工具"]
  RUN -->|需要证据| TOOL["执行只读工具"]
  RUN -->|其他情况| LLM["回答模型"]
  TOOL -->|结果或失败信息| LLM
  LLM -->|尚有步骤且请求工具| TOOL
  LLM -->|结束或预算耗尽后收尾| SAVE["结束 Trace · 事务提交回答和引用"]
  SAVE --> RESULT["JSON 结果或 SSE 最终事件"]
```

| 位置 | 负责的边界 |
| --- | --- |
| [网关注册](../application/gateway/src/GatewayRoutes.cc)、[流式处理](../application/gateway/src/handlers/StreamChatHandler.cc) | 暴露 `/v1` 白名单，校验请求和连接条件，转发 `Last-Event-ID` |
| [FastAPI 路由](../application/rag/api/v1/routers/agent_router.py) | 用请求模型校验输入，检查会话存在，选择 JSON 或 SSE，序列化 Trace 查询结果 |
| [流式订阅](../application/rag/agent/streaming/agent_streaming_service.py) | 维护已编号事件、订阅者和独立生产任务。客户端断开只取消订阅，重连读取缓存 |
| [问答服务](../application/rag/agent/chat_service.py) | 创建 `PROCESSING` 用户消息，调用编排器，将结果交给[消息仓储](../application/rag/modules/chat/repo.py)提交。异常时尝试条件更新为 `FAILURE` |
| [编排入口](../application/rag/agent/orchestrator.py)、[执行器](../application/rag/agent/agent_runner.py) | 管理只读工具、路由、消息上下文、模型循环和 Trace。每次 `run` 创建独立执行器，避免并发请求共享权限与去重集合 |
| [Trace 服务](../application/rag/agent/trace/trace_service.py)、[数据访问](../application/rag/agent/models.py) | 保存运行、步骤与工具调用，供 API 查询和用量归集 |

路由层只处理传输适配。两种入口都在 `run_agent_turn` 中发起实际业务，因此普通 JSON 调用也会保存会话消息与 Trace。修改工具策略时，优先检查执行器及其测试，避免在两个 HTTP 入口各实现一遍。

## 3. 意图如何决定工具权限

### 模型配置

[运行配置](../application/rag/core/config.py)从环境变量读取，部署参数见 [模型部署](model_deployment.md)。修改后重启受影响的 API 和 Worker。

| 用途 | 关键配置与默认行为 |
| --- | --- |
| 回答模型 | `LLM_ENABLE=true`。`LLM_PROVIDER=api` 时指定含 `/v1` 的 `LLM_BASE_URL`、`LLM_MODEL` 和服务所需凭据。`local` 使用 `VLLM_BASE_URL`、`VLLM_SERVED_MODEL_NAME` 和 `VLLM_API_KEY`，自动规范化末尾的 `/v1` |
| 歧义分类 | 显式设置 `ROUTER_LLM_MODEL`。未配置时歧义问题进入 `fallback`。`ROUTER_LLM_BASE_URL` 默认沿用回答模型地址，仅同一地址可继承 `LLM_API_KEY`。独立地址按需设置 `ROUTER_LLM_API_KEY` |
| 分类预算 | `ROUTER_LLM_TIMEOUT_SECONDS=5`、`ROUTER_LLM_MAX_TOKENS=96`。`ROUTER_LLM_TOKEN_LIMIT_FIELD` 缺省沿用 `LLM_TOKEN_LIMIT_FIELD` |
| 检索与重排 | 召回使用 LanceDB。离线环境可设 `RERANK_LOCAL_FILES_ONLY=true`、`RERANK_DOWNLOAD_IF_MISSING=false`。`RERANK_FALLBACK_TO_RECALL=true` 时重排不可用可保留召回顺序 |

`LLM_ENABLE=false` 同时禁用分类与回答请求。只有轻量分类器缺失时，主模型仍可工作。需接入微调产物时，分别参见[意图训练](intent_training.md)和[检索训练](retrieval_training.md)，训练产物需按部署协议接入相应服务。

### 从输入到决策

[意图路由](../application/rag/agent/intent_router.py)先规范大小写、空白和句末标点。完整问候与纯元数据查询必须匹配整句。混合元数据意图优先交给分类器，避免忽略“并总结其内容”这样的后半句。

| 输入示例 | 来源和原因 | 行为 |
| --- | --- | --- |
| 你好！ | `rule / greeting` | `agent`，关闭正文检索 |
| 当前知识库有哪些文档？ | `rule / metadata_query` | `agent`，允许文档列表工具 |
| 查看 document_id=7 的文档详情 | `rule / metadata_query` | `agent`，允许元数据查询 |
| 查询消息 3 的引用 | `rule / metadata_query` | `agent`，可查已保存的引用 |
| 根据项目文档总结系统架构、检索《模型部署》 | `rule / project_document_code_intent` | `rag`，检索工具可用时先检索 |
| 什么是 embedding？、继续解释上面的模块、列出文档并根据项目文档总结架构 | 交给模型 | 路线取决于分类输出或降级策略 |

歧义问题至多调用分类器一次。输入包括当前问题、最近 4 条消息（合计最多 2000 个正文字符，优先保留最新内容）和会话摘要前 1000 字符，不引入跨会话用户记忆。[模型服务](../application/rag/modules/llm/service.py)以温度 0 请求 `/chat/completions`，关闭工具、重试和续写。输出经 JSON 解析后只能包含 `route` 一个字段，取值 `rag` 或 `agent`。带 Markdown 围栏、额外字段、工具调用或 `finish_reason=length` 均视为无效。

- `route=rag` 且 `knowledge_search_available=true` 时，后端先用原问题构造一次标准 `knowledge_search` 调用，`force_knowledge_search=true`。如果工具缺失或权限不符，记录 `tool_unavailable_reason=knowledge_search_unavailable`，提示模型说明无法访问正文。
- `route=agent` 同时从模型工具声明和执行白名单移除 `knowledge_search`。其余只读工具仍可用。`knowledge_search_available` 表示路由前的注册可用性。
- `route=fallback` 让主模型自主判断是否检索。`model_not_configured`、`model_timeout`、`model_request_failed`、`invalid_model_output` 分别用于排查未配置、超时、请求失败、输出格式异常。分类失败与回答是否成功应分开统计。

在同步响应 `data.routing`、SSE `final.routing`、运行记录 `meta_json.routing` 和助手消息 `meta.routing` 中可核对同一决策。`routing.usage` 独立记录分类消耗，主模型的 token 汇总不含这部分。

## 4. 记忆、步骤预算与并发

[记忆加载](../application/rag/agent/memory/session.py)先从数据库读取会话和所属用户，再构造输入。顺序为系统提示、用户记忆、会话摘要、近期对话、当前问题。当前问题只放一次。过滤失败、未完成、当前及更晚的消息，保留有正文的用户与助手消息。

| 上下文 | 数据范围 | 预算与更新条件 |
| --- | --- | --- |
| 近期对话 | 截至本次用户消息，最多读最近 500 条，清洗后取最后 8 条消息 | 按消息计数，一问一答通常占两条 |
| 会话摘要 | 仅当前会话，排除近期 8 条和上次已总结部分 | 读取的原始窗口超过 12 条才考虑入队，计数含当前问题。源内容约 2000 token，摘要约 300 |
| 用户记忆 | 同一用户的多次会话，按消息编号增量选择 | 首次至少 4 条有效候选，此后至少 6 条。源内容约 2400 token，记忆约 400 |

预算按空白分词或字符估算，实际模型 tokenizer 的计数可能不同。[摘要更新](../application/rag/agent/memory/updates.py)异步提交给 Celery，源消息上限和已处理到的消息编号控制增量更新。当前请求使用上次已保存内容，摘要任务失败时旧内容仍可用。记忆文本会清洗部分指令注入模式，仍须把历史内容、网页和文档片段视作不可信输入。

[编排配置](../application/rag/agent/orchestration_config.py)默认 `max_steps=3`，由后端设置。前置分类不占步数。步骤编号从 0 开始。

1. `rag` 强制检索时，第 0 步为 `forced_tool_call`，随后还有两次常规模型决策机会。其他路线从第 0 步直接进入 `llm_decision`。
2. 回答模型可直接给出 `final_answer`，也可在一步中返回多个工具调用。执行器按顺序执行，分别把结果以 `role=tool` 和对应 `tool_call_id` 放回上下文，再交给模型。
3. 若第 3 步结束仍在请求工具，额外执行一次禁用工具的 `llm_finalization`，要求基于现有观察给出结论或说明证据不足。此时记录 `decision=max_steps_final_answer`、`termination_reason=max_steps`，所以 `steps_used` 可以是 4。工具调用总数也可能超过 3。

执行器用 `asyncio.to_thread` 处理同步模型请求、记忆读取和 Trace 操作。各工具也将数据库或向量查询移到工作线程，事件循环可以继续推送步骤、心跳和处理超时。`asyncio.wait_for` 限制等待时间，不能撤销已经发送的 HTTP 请求或停止底层线程中的同步查询。超时后该次工具按失败处理，迟到的返回值不会再追加到答案。

## 5. 四个只读工具

[工具注册表](../application/rag/agent/tools/registry.py)导出允许调用的声明。执行前再次检查工具名、路由权限、`readonly` 权限和参数 Schema。多余字段、类型错误、超出边界或缺少必填字段均会导致失败。

| 工具 | 参数 | 等待上限 | 成功时的 `data` |
| --- | --- | --- | --- |
| [knowledge_search](../application/rag/agent/tools/local/knowledge_tools.py) | 非空 `query`，可选 `top_k=1–20`，默认取 `RETRIEVAL_RERANK_TOP_K`（初始 5） | 30 秒 | `results`、`total`、`retrieval`。包含正文、匹配查询和分数 |
| [list_ready_documents](../application/rag/agent/tools/local/document_tools.py) | 可选 `limit=1–1000`，默认 100 | 10 秒 | `documents`、`total`。筛选已索引且未失败的资料 |
| [get_document_detail](../application/rag/agent/tools/local/document_tools.py) | 正整数 `document_id` | 10 秒 | `document_id`、`title`、`status`、`chunk_count`、`created_at`，仅元数据 |
| [list_message_citations](../application/rag/agent/tools/local/citation_tools.py) | 正整数 `message_id`，传助手消息编号 | 10 秒 | `message_id`、`citations`、`total`。只读已保存的引用，每条片段最多取 600 字符再附截断标记 |

**会话作用域。** [工具上下文](../application/rag/agent/tools/scope.py)把已加载会话的 `user_id` 绑定到 `ContextVar`，随 `to_thread` 传播，调用结束恢复。模型无权指定用户。资料详情超出范围时按未找到处理，引用查询同时限定消息归属与来源文档，越界时不返回其条目。同一用户的不同会话可以查询其已有引用。应用部署仍需校验调用者是否有权操作所传的 `session_id`，网关密钥或前端切换用户都不能代替这层授权。

**结果协议。** [tool_protocol.py](../application/rag/agent/tool_protocol.py)要求 JSON 对象恰有 `ok`、`error`、`data` 三个字段。成功为布尔真、空错误和数据对象，失败为布尔假、非空错误字符串和数据对象。下例是一次正常的空列表结果。

```json
{"ok":true,"error":null,"data":{"documents":[],"total":0}}
```

工具返回未封装的字典、结构错误、含非有限数值或无法序列化的结果时，执行器生成带空数据对象的规范错误。模型会收到失败信息，但失败结果不能贡献引用。一次运行中，以工具名和按键排序的参数生成调用签名，重复调用会被记成 `FAILED`，`data.skipped=true`、`data.reason=duplicate_tool_call`，实际查询只执行一次。

## 6. 检索分数如何变成引用

### 多路查询与重排

1. `build_rewritten_queries` 先规范空白，保留原始问题，再去掉部分中文口语词与英文停用词，生成关键词查询。按向量、检索、上传、网页等预设领域词表扩展，去重后最多 4 路，逐路执行。该步骤无需另一个生成模型。
2. 各路共用[检索服务](../application/rag/modules/retrieval/service.py)。在当前用户就绪文档内校验索引类型、embedding 模型和维度。LanceDB 召回候选，MySQL 按文档范围和片段编号补齐正文。启用重排时每路候选数上限为 `max(top_k, RETRIEVAL_DENSE_TOP_K)`，后者默认 50。禁用时直接取 `top_k`。
3. [重排服务](../application/rag/modules/retrieval/reranker_service.py)尝试用 CrossEncoder 对问题与候选片段打分，每路保留至多 `top_k` 条。主查询遇到无可用索引、模型不匹配等明确不可恢复错误会提前停止。部分查询失败时仍可合并其他成功结果，全部失败才返回工具错误。
4. 多路合并优先按 `chunk_id` 去重，缺失时依次使用 `(doc_id, chunk_index)` 和正文或片段前 300 字符。合并后按下式排序，再取前 `top_k` 条。

$$
s(c) = \max_{r \in R(c)}
\left\{f(s_{\mathrm{rerank},r}),\,f(s_{\mathrm{score},r}),\,f(s_{\mathrm{LanceDB},r})\right\}
$$

这里的 $R(c)$ 表示命中片段 $c$ 的查询集合。函数 $f$ 把数值舍入到 6 位小数，缺失或无法转换时记 0。同分优先保留最佳分所在查询序号较小的结果。`matched_queries` 和 `retrieval_routes` 记录所有命中来源。`route_score` 只是合并排序分数，三个来源的尺度未经校准。若某项缺失而其余项均为负值，最大值可能是 0。不能将此分数解释为回答正确概率。

### 检索和引用的统计边界

- `result.data.retrieval.query_rewrite.route_count` 记录计划路数。`successful_route_count`、`failed_route_count` 和 `errors` 描述实际执行。`route_metrics` 提供各成功路的命中数和指标。只有第 0 路开启检索监控记录，顶层耗时、候选数等来自第一条成功路线。查看整个工具的墙钟耗时请读 `tool_result.latency_ms`。
- 单条命中 `content` 默认保留前 800 字符，过长时附截断标记。执行器从所有成功的 `knowledge_search` 观察中提取带 `doc_id`、`chunk_id`、`chunk_index` 的记录，按 `(doc_id, chunk_id)` 首次出现顺序去重。`snippet` 保留前 300 字符，引用分数取命中的 `score`。
- 响应的 `retrieval` 展示最后一次带检索详情的成功查询。`citations` 可以累计多次调用的结果，数量与最后一次 `retrieved_count` 可能不同。引用说明检索曾返回这些片段，不能证明回答的每句话都由片段支持。验证时还要逐条对照原文。

## 7. 用 Trace 复核一次回答

先执行[接口联调第 3 节](api.md)建立测试用户、会话和就绪文档，沿用同一 Bash 终端。以下命令会创建新问题。流式调用完成后也可直接用 `done.meta.run_id` 查询第二段命令中的记录。

```bash
REQ=$(jq -nc --argjson sid "$SESSION_ID" \
  '{session_id:$sid,message:"根据项目文档总结部署步骤。"}')
RESULT=$(curl -fsS "${JSON_ARGS[@]}" "$GATEWAY/v1/agent/chat" -d "$REQ")
jq '.data | {run_id,message_id,answer,routing,retrieval,citations}' <<<"$RESULT"
RUN_ID=$(jq -er '.data.run_id' <<<"$RESULT")
```

```bash
curl -fsS "${AUTH_HEADERS[@]}" "$GATEWAY/v1/agent/runs/$RUN_ID" |
  jq '.data.run | {id,status,user_message_id,total_steps,total_tool_calls,total_tokens,
    routing:.meta_json.routing,termination_reason:.output_json.termination_reason,error_message}'
curl -fsS "${AUTH_HEADERS[@]}" "$GATEWAY/v1/agent/runs/$RUN_ID/steps" |
  jq '.data.steps[] | {step_index,step_type,status,decision,latency_ms,
    calls:[.tool_calls[] | {tool_name,status,latency_ms,result_preview,error_message}]}'
curl -fsS "${AUTH_HEADERS[@]}" "$GATEWAY/v1/sessions/$SESSION_ID/messages" |
  jq --argjson run "$RUN_ID" '.data.items[] | select(.meta.agent_run_id==$run)
    | {message_id,status,content,citations}'
```

| 核对对象 | 正常现象 | 出现差异时怎么查 |
| --- | --- | --- |
| 运行 | 请求的 `trace_id` 用于关联与续传。数据库 `run_id` 定位执行。`agent_version` 和 `meta_json.prompt_version` 默认分别为 `rag-agent-v1` 和 `rag-agent-prompt-v1` | 检查 `meta_json.routing` 与 `meta_json.tools`。没有首轮强制工具时确认是否命中证据规则、工具是否可用 |
| 步骤 | `agent_step` 从 `RUNNING` 到 `SUCCESS`。三种模型决策 `tool_call`、`final_answer`、`max_steps_final_answer` 在模型返回耗时时带 `latency_ms` | 模型步骤耗时只覆盖模型调用。强制检索没有模型耗时，缺失值应显示为空 |
| 工具 | `tool_call` 后跟 `tool_result`，工具本身的耗时见 `latency_ms`。`tool_call_id` 关联模型消息，`tool_call_row_id` 标识数据库行 | 先看 `result_preview` 和 `error_message`，再核对 `arguments_json`、`result_json`。工具可以失败而模型仍给出说明，此时步骤或运行仍可成功 |
| 传输 | 实时工具记录后，非空答案整段以一次 `delta` 发出，再发 `final`、`done`。`final.e2e_latency_ms` 包含这轮业务和保存时间 | `gateway_metrics.ttft_ms` 可能只测到首条步骤，不能据此判断答案首字速度。断线保留最后完整 `id`，按[续传规则](api.md)恢复 |
| 最终消息 | 助手 `meta.agent_run_id` 对应运行编号，`message_id` 与返回值一致，`citations` 可从历史读取 | Trace 在消息事务前结束。若 Trace 显示成功却收到错误终帧，核对用户消息状态、助手消息、引用和保存异常 |

Trace 可能包含原始问题、对话历史、工具参数、模型返回和文档片段，`result_preview` 最长可达 2000 字符。限制运行记录和事件流的访问，排查时只导出必要字段并脱敏。当前 Agent 只执行单轮内、受步数约束的只读工具，不提供跨请求自主执行、写入型工具或独立的租户鉴权。

## 8. 回归检查

在安装应用测试依赖的环境，从 `model_lab/` 执行以下离线回归，分别覆盖路由、工具协议与实现、并发用户范围、Trace、会话记忆和断线回放。

```bash
python -m pytest -q \
  tests/test_agent_async_execution.py tests/test_agent_orchestrator.py \
  tests/test_tool_protocol.py tests/test_user_scope.py \
  tests/test_agent_routing_transport.py tests/test_chat_resumable_stream.py \
  tests/test_session_summary.py tests/test_agent_api.py \
  tests/test_agent_streaming_service.py tests/test_agent_trace_service.py \
  tests/test_intent_router.py tests/test_citation_tools.py \
  tests/test_get_document_detail_tool.py tests/test_knowledge_search_tool.py \
  tests/test_list_ready_documents_tool.py
```

集成验证需启动实际服务。运行 `bash scripts/e2e_all.sh ./README.md` 可检查普通问答，再用第 7 节的 Agent 请求核对同一类问题。对路由、召回和回答质量分别验收。仅有 HTTP 200、工具成功或非空引用，都不足以证明回答内容正确。
