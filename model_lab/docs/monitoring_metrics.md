# RAG 监控指标与故障定位

[文档目录](README.md) · [应用压测](performance_test_guide.md) · [检索评估](rag_evaluation_roadmap.md) · [数据库关系](数据库关系.md)

先看 `samples` 确认样本，再看依赖状态和任务积压，最后对照同一条请求的阶段计时。仪表盘混合了系统瞬时采样、全表计数、进程内计数及近期请求统计。这四类数据的时间范围不同。

## 读取监控概览

从项目根目录执行。下面使用与[端到端脚本](../scripts/e2e_all.sh)相同的网关鉴权方式。响应遵循 `{code, message, data}`，下文路径均相对 `data`。

```bash
source scripts/env.sh
load_dotenv .env
mapfile -t auth_headers < <(build_gateway_auth_headers)
curl -fsS "${GATEWAY_BASE_URL:-http://127.0.0.1:8080}/v1/monitor/overview" \
  "${auth_headers[@]}" | python -m json.tool
```

[Gateway](../application/gateway/src/GatewayRoutes.cc) 转发到 `GET /internal/monitor/overview`。[监控服务](../application/rag/modules/monitor/service.py)在本次请求中探测依赖、采集资源、查询任务和文档，再读取[请求聚合](../application/rag/modules/monitor/request_metrics.py)。

| 数据范围 | 重点字段 | 判读 |
| --- | --- | --- |
| 本次探测 | `services.mysql`、`redis`、`worker` | MySQL 执行 `SELECT 1`，Redis 执行 ping，Worker 优先依据 Celery inspect.stats 的有效回复，无有效回复时才尝试 ping。两次都无回复时标记异常 |
| 配置与进程 | `services.llm`、`embedding`、`api` | LLM 启用且配置了地址时为 `ok`，还需真实生成验证。Embedding 为 `unknown`，API 汇总成功时为 `ok` |
| 主机采样 | `system`、`gpu`、`gpu_scope` | CPU、内存、存储目录所在磁盘和逐卡利用率、已用显存、温度。网络速率未采集，缺少 psutil 时系统采样为空值 |
| 任务全表 | `queue.pending`、`running`、`failed` | 分别计 `PENDING`、`STARTED/PROGRESS`、`FAILURE/FAILED`。`throughput.worker_queue_depth` 为前两项之和，包含执行中的任务，历史失败也会留在表中 |
| Worker 探测 | `queue.worker_count`、`throughput.celery_concurrency_configured`、`celery_concurrency_observed` | 有效 stats 或后备 ping 回复数、本地配置值、inspect 收到的各池并发上限之和。后者缺失时为 `null` |
| 文档全表 | `rag.documents_ready`、`total_chunks`、`max_document_size_bytes` | 已索引文档数、所有文档的切片总数、配置的上传字节上限。MySQL 计数失败可能回退为零，应同时看依赖状态 |
| 当前进程 | `throughput.concurrent_sessions`、`active_sse_connections` | 正在生成的不同会话数、流式生成任务数。仅覆盖当前进程的普通问答。后台生成可能在浏览器断开后持续，多进程和独立 Worker 不共享计数 |

`MONITOR_GPU_IDS` 支持逗号分隔的物理卡号、`all` 和 `none`。留空时使用服务的 CUDA 可见设备与禁用配置推断范围，无法推断时取整机。`gpu_scope.source` 标记来源，`ids` 给出过滤范围。`gpu=[]` 也可能由缺少 `nvidia-smi`、命令超时或筛选为空导致。对照逐卡数据排查显存不均衡。

## 统计窗口与分母

默认取最近 `MONITOR_METRICS_WINDOW_SECONDS=300` 秒内写入的 `request_metrics`，按 `id` 逆序最多 `MONITOR_METRICS_MAX_ROWS=5000` 条。窗口由所有请求类型共享。`samples.total` 达到上限时可能发生截断，建议缩短窗口或调整行数上限，并单独核对请求量。

| 字段 | 样本与计算方式 |
| --- | --- |
| `samples.chat`、`samples.ingest` | 异步加流式普通问答记录数、入库记录数，均包含失败。独立检索还会计入 `samples.total` |
| `throughput.qps` | 普通问答记录数除以整个窗口秒数，包含失败。若 300 秒窗口写入 30 次问答，其中 3 次失败，QPS 仍为 0.1 |
| `quality.error_rate`、`timeout_rate` | 所有记录中状态非 `success` 的占比、`timed_out` 为真的占比。超时判断依赖错误文本，两者可重叠。网关拒绝等未写库的请求不计入 |
| `quality.citation_count_avg`、`no_context_ratio` | 成功问答中有效引用计数的平均值、成功问答中 `context_mode=no_context` 的比例。需要区分模型回答、无上下文提示和模拟降级 |
| `quality.retrieval_eval_samples`、`recall_at_k_avg`、`mrr_avg`、`ndcg_avg` | 有标注的独立检索样本数及每项的逐查询均值，缺少标注时均值为空 |

普通问答的内部检索耗时随问答记录一起写入，避免重复记一条检索。Agent 运行本身不计入 `samples.chat`。其知识工具可产生独立检索记录，单次工具调用的多个改写查询只对首条启用监控。完整调用次数和步骤耗时应对照[Agent 路由与跟踪记录](rag_evaluation_roadmap.md)。

时延和切片数各自只统计有效值。`last` 取最新一条有值的记录，`avg` 为算术平均，`p50/p95/p99` 按升序下标 $(n-1)p$ 线性插值，保留一位小数。缺测为 `null`，零毫秒是有效样本。`latency` 内的业务耗时为对应分布的 P50。`latency.api_ms` 单独计时，只覆盖本次概览请求中资源采样前的处理。

## 对齐计时边界

| 概览字段 | 起点、终点与限制 |
| --- | --- |
| `ingest.document_parse_ms`、`ingest.chunk_count` | 成功入库记录的 `extra_json.text_extract_ms` 与 `chunk_count`。解析只计文本提取，索引重建一般缺少该值 |
| `experience.ingest_ready_ms` | 成功入库的文档创建至索引就绪，包含排队。旧文档重建会带入文档年龄，测新入库时单独分组 |
| `quality.retrieval_ms` | 有值的问答与检索记录，含失败。包括文档范围和索引校验、问题编码、向量召回、回表和可选重排 |
| `quality.lancedb_ms` | `extra_json.lancedb_ms`，含 LanceDB 搜索和 MySQL 补全正文，已计入检索总耗时 |
| `experience.ttft_ms` | 成功流式问答从应用开始处理到首个非空正文片段，含检索。模拟回答和无上下文提示也可产生首段 |
| `experience.e2e_latency_ms` | 成功普通问答从应用开始处理到生成和用量计算完成，排除异步排队、最终写库及网络传输 |

[网关首字节](../application/gateway/src/clients/PythonSSEClient.cc)事件 `gateway_metrics` 可使用 ID 0，它的 `ttft_ms` 只衡量从网关请求上游到收到首批流数据。流式记录的 `extra_json.llm_ttft_ms` 衡量模型调用。用户等待时间请用[客户端压测](performance_test_guide.md)的首个非空 `delta` 及完整 `done` 计时。比较时按同一请求关联阶段，直接相减不同分布的 P95 会误判瓶颈。

## 用人工标注核对检索

下例仅在隔离环境的内部服务执行。将用户、文档和证据 ID 替换为同一版本的真实标注。该调用会执行检索、写入指标，可能调用计费的嵌入服务。

```bash
curl -fsS -X POST "${PYTHON_BASE_URL:-http://127.0.0.1:8000}/internal/search" \
  -H 'Content-Type: application/json' \
  -d '{"user_id":1,"doc_id":1,"query":"智能指针如何转移所有权？","top_k":5,"relevant_chunk_ids":[123]}' \
  | python -m json.tool
```

[检索评估代码](../application/rag/modules/retrieval/service.py)按最终排名评估。`relevant_chunk_ids` 是正整数全局 ID，`relevant_chunk_indexes` 是从零开始的文档内序号，只能用于单文档。两组标注互斥。重复证据仅计一次。

- `recall_at_k` 为 `relevant_hit_count / relevant_count`，衡量前 K 条覆盖了多少标注证据。
- 单条 `mrr` 为首个命中名次的倒数，未命中为 0。多条样本取均值。
- `ndcg` 使用二元相关性。第 $i$ 名命中贡献 $1/\log_2(i+1)$，累加后除以理想排名前 $\min(K, |R|)$ 名的贡献总和，$R$ 为相关证据集合。

只有一条相关证据且排第 2 名时，三项分别为 1、0.5、约 0.63093。端到端脚本会利用首条已有引用验证采集通路，应将这些样本与独立人工标注分开。重切片后应依据原文重新映射证据。

## 成本与排查

`cost` 统计成功问答和成功入库中有值的记录。优先取提供方 token 用量，缺失时按空白分词数或字符数估算，消息还包含角色和固定开销。问答记录 `extra_json.token_source=estimated` 表示至少一项用了估算。模型回答将问题嵌入估算一并计入，入库按切片的 `tokens_est` 总和计费。

$$
C_{\rm chat}=(T_{\rm in}P_{\rm in}+T_{\rm out}P_{\rm out}+T_{\rm query}P_{\rm emb})/1000
$$

单价依次为 `LLM_PROMPT_COST_PER_1K_TOKENS`、`LLM_COMPLETION_COST_PER_1K_TOKENS`、`EMBEDDING_COST_PER_1K_TOKENS`，单位为美元每千 token，默认均为 0。`cost_per_request_usd` 与 `cost_per_document_usd` 仅供预算估算，未覆盖硬件、重排和所有失败消耗。

| 症状 | 先核对 |
| --- | --- |
| 窗口内没有数据 | 检查请求是否已结束、`request_metrics` 是否存在及应用日志。缺表会关闭当前进程的指标读写，完成建表后需重启相应进程 |
| 文档卡在处理中 | 对照父任务与 `meta.embedding_task_id`，检查 Worker、切片数和[容量诊断](rag_ingest_retrieval_capacity.md) |
| 首段变慢 | 先看独立检索的 `data.metrics.embedding_ms`、`lancedb_ms`、`rerank_ms`，再核对模型首段和客户端计时 |
| 回答快但证据偏离 | 固定问题集和文档版本，对比召回候选、回表成功数、重排后排名和实际引用，按[评估路线](rag_evaluation_roadmap.md)检查证据覆盖 |
