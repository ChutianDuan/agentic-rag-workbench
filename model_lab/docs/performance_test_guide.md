# RAG 应用压测与结果判读

[文档目录](README.md) · [评估方法](model_evaluation.md) · [压测入口](../evaluation/benchmark_rag.py) · [监控指标](monitoring_metrics.md)

用户看到第一段回答之前，应用已经完成了文档筛选、查询嵌入、LanceDB 召回、MySQL 回表和可选重排。判断慢在哪里，先把文档入库、异步问答和流式问答分开测，再对照[直连生成服务的基线](model_evaluation.md#性能矩阵)。

## 先验证环境

以下命令从 `model_lab/` 执行。准备可写入的隔离环境和现有测试用户。压测会创建文档、会话、消息和后台任务，可能调用计费模型。先按[部署说明](environment.md)确认数据库、Redis、FastAPI、Celery Worker、Gateway 和模型可用。检查[数据库脚本](../application/db/)已建好 `request_metrics` 表。测真实生成时，在应用环境关闭 `CHAT_ENABLE_MOCK_FALLBACK`，避免模型异常被模拟回答掩盖。

```bash
python -m pip install -r evaluation/requirements.txt
bash scripts/start_all.sh status
python -m evaluation.benchmark_rag --help
curl -fsS http://127.0.0.1:8000/internal/monitor/overview
```

- 压测进程读取 `GATEWAY_BASE_URL` 和 `PYTHON_BASE_URL`，默认地址分别为 `http://127.0.0.1:8080` 和 `http://127.0.0.1:8000`。可用 `--gateway-base-url`、`--python-base-url` 覆盖。
- 网关启用鉴权时，在当前终端导出目标 `GATEWAY_BASE_URL` 和对应的 `GATEWAY_API_KEY` 或 `GATEWAY_API_KEYS`，后者取首项。请求头默认是 `X-API-Key`，由 `GATEWAY_API_KEY_HEADER` 指定。Python 压测命令不加载 `.env`。
- 只有目标地址与环境配置的网关一致时才发送密钥。未设置 `GATEWAY_BASE_URL` 时只认默认网关。地址比较会去掉末尾的斜杠和 `/v1`。用 `--gateway-base-url` 临时切换主机、端口或路径前缀时，不会沿用旧密钥。内部 API 调用始终不携带网关密钥。
- 只做离线检查，可运行 `python -m pytest -q tests/evaluation/test_rag_benchmark.py`。[测试](../tests/evaluation/test_rag_benchmark.py)在本机临时端口模拟网关和内部 API，不写业务库。

## 建立可复现的基线

`--file` 和 `--doc-id` 二选一。新文档先经 `/v1/documents` 上传，轮询解析任务，取得 `meta.embedding_task_id` 后继续等待向量化任务成功。复用已有索引时传 `--doc-id`，跳过上传与入库。异步、流式分别形成一个并发阶段，先后执行。

```mermaid
sequenceDiagram
    participant C as 压测客户端
    participant G as Gateway
    participant P as FastAPI
    participant W as Worker
    C->>G: 上传测试文档
    G->>P: 创建入库任务
    P->>W: 解析、切片、向量化
    C->>G: 轮询解析与向量化任务
    G-->>C: 索引完成
    C->>G: 提交异步问答
    G->>P: 创建消息与任务
    P->>W: 检索与生成
    C->>G: 轮询问答任务
    G-->>C: 问答结果与服务端指标
    C->>P: 为流式问答创建用户消息
    C->>G: 发起 SSE
    G-->>C: 首个非空 delta
    G-->>C: 回答与引用提交后返回 done
```

下面示例假设测试用户 ID 为 1，若使用其他用户，替换 `user_id`。首步只测入库，结果写入全新目录。`--timeout-seconds` 默认 90，解析与向量化共用轮询期限。长文档或冷启动可按需调大。

```bash
user_id=1
mkdir -p runs/evaluation
batch=$(mktemp -d runs/evaluation/rag-XXXXXXXX)
python -m evaluation.benchmark_rag --user-id "$user_id" \
  --file README.md --async-requests 0 --stream-requests 0 \
  --output "$batch/ingest.json"
doc_id=$(python -c 'import json, sys; print(json.load(open(sys.argv[1]))["doc_id"])' "$batch/ingest.json")
```

沿用同一终端。先给异步、流式各一次预热，随后逐档测试。每个阶段独立留档，避免把轮询和流式耗时混在一起。以下每档 6 次只适合初步排查，大样本测试需根据负载与成本预算调整次数。若只需验证接通，执行预热命令即可。

```bash
python -m evaluation.benchmark_rag --user-id "$user_id" --doc-id "$doc_id" \
  --async-requests 1 --stream-requests 1 --concurrency 1 --output "$batch/warmup.json"

for c in 1 2 4; do
  python -m evaluation.benchmark_rag --user-id "$user_id" --doc-id "$doc_id" \
    --async-requests 6 --stream-requests 0 --concurrency "$c" --top-k 3 \
    --output "$batch/async-$c.json" || break
  python -m evaluation.benchmark_rag --user-id "$user_id" --doc-id "$doc_id" \
    --async-requests 0 --stream-requests 6 --concurrency "$c" --top-k 3 \
    --output "$batch/stream-$c.json" || break
done
```

固定问题可用 `--question`，默认询问“这份文档讲了什么？”。固定文档、问题、模型、检索配置、硬件和 `CELERY_CONCURRENCY`。重复同一提示词可能命中缓存，正式测量还应按实际长短问题分布分别采样。每次都有 JSON 标准输出，没传 `--output` 时默认保存到 `runs/evaluation/<运行编号>/rag.json`，已有文件不会覆盖。

## 对齐时间与分母

[后台异步生成](../application/rag/modules/chat/runtime_service.py)和[流式生成](../application/rag/modules/chat/streaming_service.py)都在保存最终答案前计算服务端延迟。客户端和服务端分开汇总，每个时延对象包含 `count`、`mean`、`p50`、`p95`、`p99`、`min`、`max`。只统计成功且有对应字段的请求。空样本时分位值为 `null`，真实的 0 毫秒会保留。单位均为毫秒。

| JSON 字段 | 起点与终点 |
| --- | --- |
| `ingest.timings_ms` | 新文档的文本提取、切片、写入、向量化与索引计时。仅重建索引时没有前三项，监控聚合也不会虚构一次解析 |
| `ingest.server_ingest_ready_ms` | 服务端从文档创建到索引可用的时间。对照 `ingest.chunk_count` 和 `ingest.embedding_tokens` 比较不同文档的工作量 |
| `experience.ingest_ready_time_ms` | 发起上传到观察到向量化成功。跳过上传时为空 |
| `experience.client_ttft_ms` | 发起流式请求到收到首个非空 `delta`，跳过心跳及网关首字节事件 |
| `experience.ttft_ms` | 应用开始处理流式问答到首次生成正文片段，包含检索 |
| `experience.client_e2e_latency_ms` | 提交异步任务到轮询成功，或发起流式请求到收到完整 `done` 帧，含网络及持久化等待 |
| `experience.e2e_latency_ms` | 应用开始处理问答到模型生成与用量计算结束，不含最终写库和异步排队 |

客户端问答计时不含创建会话，流式计时也不含预先创建用户消息。异步任务一般每 0.5 秒轮询一次，因此即使生成时间相同，客户端也可能多等待一个轮询间隔。`--timeout-seconds` 对 SSE 控制单次读取等待时间，不能当成整条流的绝对期限。首个 `gateway_metrics` 可用 ID 0。SSE 事件必须有类型和递增 ID。错误事件、缺少结束帧、编号回退都计为失败。

| 维度 | 复核办法 |
| --- | --- |
| 吞吐 | `throughput.qps` 为成功问答数除以两阶段总墙钟时间，包含建会话等准备操作，不包含上传。监控页是滑动窗口，数值可能不同 |
| 稳定性 | `stability_quality.error_rate` 和 `timeout_rate` 均以全部问答尝试为分母。客户端连接或读取超时、任务轮询超期同时计入 `counts.failed_requests` 和 `counts.timed_out_requests`。普通连接失败仅计入失败数。任一问答失败会返回退出码 1 |
| 采样 | `monitor_snapshot` 记录有效采样数、错误数、并发会话、队列深度和活跃 SSE 的观测峰值。默认每次采样后等待 0.5 秒。一次采样至少要读到一项有效计数。某项从未观测到时，快照和 `throughput` 中该峰值均为 `null`。实际观测到的 0 会保留 |
| 质量 | `stability_quality.retrieval_ms`、`citation_count_avg` 和 `no_context_ratio` 针对成功问答。命中数不能证明答案正确，应抽查引用并用人工标注评测排名 |
| 成本 | `cost` 汇总输入与输出 token 均值和单次成本。应用缺少模型用量时可能采用估算，单价由 `LLM_PROMPT_COST_PER_1K_TOKENS`、`LLM_COMPLETION_COST_PER_1K_TOKENS`、`EMBEDDING_COST_PER_1K_TOKENS` 决定。未配置单价时零值不代表免费 |

## 定位瓶颈与留档

1. 客户端异步 P95 升高而服务端耗时稳定时，先看 Worker 队列、任务状态查询和轮询频率。不要直接相减两组分位数来估算单次排队时间。
2. 首字变慢时，用检索请求的 `metrics.embedding_ms`、`metrics.lancedb_ms`、`metrics.rerank_ms` 分拆检查。`lancedb_ms` 包含 MySQL 补正文。再用 `python -m evaluation.benchmark_chat --model local-llm --mode both --requests 2` 对照生成服务，务必替换服务名。
3. `no_context_ratio` 上升时，核对索引状态、向量模型与维度、`top_k` 和问题是否超出文档范围。已更换嵌入空间的文档需要重新建立索引。
4. 选择目标档连续运行多批，记录停止施压后队列是否回落。若吞吐趋平、排队或错误持续上升，先降低负载并定位瓶颈。小样本的 P99 接近最大值，不能据此承诺容量。

每次将版本号、硬件、服务模型、问题集标识、缓存状态、配置、原始 JSON 和异常日志一并留档。下面的表格每个阶段、每档并发分别填写一行，保留所有重复试验，预热单独标记。

| 批次与阶段 | 并发 | 成功/尝试 | 客户端首字 P95 | 客户端全程 P95/P99 | 检索 P95 | QPS | 超时数 | 峰值队列 | 每次成本 | 结果文件 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
|  |  |  |  |  |  |  |  |  |  |  |
