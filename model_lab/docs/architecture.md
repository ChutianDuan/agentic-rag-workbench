# 项目架构与数据流

[技术手册](README.md) · [运行环境](environment.md) · [接口](api.md) · [模型部署](model_deployment.md)

## 一次模型实验的交接点

模型开发与应用各自有可独立运行的入口。二者通过可检查的文件、模型服务和评测报告交接。只有显式选定模型并重新启动对应进程，线上行为才会改变。

```mermaid
flowchart TB
    A[语料与标注] --> T1[检索训练]
    A --> T2[意图训练]
    M[本地基座] --> T1
    M --> T2
    T1 --> P[检索适配器]
    T2 --> I[路由适配器]
    P --> E[同集比较]
    I --> E
    I --> S[独立分类 HTTP 服务]
    V[本地 vLLM 或远端 API] --> B[推理与服务评测]
    S --> B
    E --> R[本地 JSON 和日志]
    B --> R
    R --> W[工作台]
    P -->|选择版本并重建索引| D[知识问答]
    V --> D
    W -->|网关| D
```

| 目录 | 负责什么 | 与下一步的接口 |
| --- | --- | --- |
| [training/retrieval](../training/retrieval/) | 构造三元组，两阶段检索 LoRA、难例挖掘与评估 | `final/` 适配器、检查点日志、`compare_summary.json` |
| [training/intent_router](../training/intent_router/) | 切分标注、LoRA、基座对照与独立服务 | 适配器及 `router_metadata.json`、质量报告、`small/large` 决策 |
| [evaluation](../evaluation/) | 模型生成、长上下文、K&K、切片与端到端服务测试 | 新建运行目录中的结果文件与逐请求指标 |
| [application](../application/) | 前端、C++ 网关、FastAPI、Celery、数据库结构 | HTTP JSON、SSE、可回查的文档与会话 |
| [scripts](../scripts/) · [tests](../tests/) | 启停、初始化、资源检查、离线测试和真实联调 | 可重复的启动方式与验收入口 |

**两种路由的目标不同。** 训练目录的二分类器决定大小模型分流。应用内部的 [Agent 路由](../application/rag/agent/intent_router.py)决定是否先检索资料。后者处理 `rag/agent` 及失败回退，它不会自动调用前者。向量微调也不会更新生成模型的权重。

## 应用在线拓扑

```mermaid
flowchart TB
    Web["工作台 / API 调用方"] -->|"/v1 和 /health"| G["Drogon 网关"]
    G -->|"/internal"| A["FastAPI"]
    G -->|保存上传记录| DB[(MySQL)]
    G -->|限流| Redis[(Redis)]
    G -->|上传文件| FS[共享文件目录]
    A -->|投递| Redis
    Redis -->|取任务| Worker["Celery Worker"]
    Worker --> FS
    A --> DB
    Worker --> DB
    A --> R["检索与重排"]
    Worker --> R
    R --> L[(LanceDB)]
    R -->|按 chunk_id 回查| DB
    A --> LLM["生成模型 API"]
    Worker --> LLM
```

[网关路由](../application/gateway/src/GatewayRoutes.cc)只登记公开端点。网关校验请求、进行访问控制、处理文件和流传输。[FastAPI 入口](../application/rag/main.py)注册统一错误响应和[薄路由](../application/rag/api/v1/routers/)。可复用的逻辑在 [modules](../application/rag/modules/) 和 [agent](../application/rag/agent/) 中，由 HTTP 处理函数和 [Celery 任务](../application/rag/tasks/)调用。

### 上传到可检索

1. [文件上传](../application/gateway/src/handlers/DocumentHandler.cc)校验后以独占方式建文件，写入 `documents`。网页导入由 [Python 文档服务](../application/rag/modules/documents/service.py)保存提取后的 Markdown。工程内上传以根目录相对路径记录，外置目录使用绝对路径。
2. [任务服务](../application/rag/modules/tasks/service.py)建立任务记录，提交解析。[索引任务](../application/rag/tasks/index_tasks.py)用父任务写入切片，并将向量化子任务的编号放进 `meta.embedding_task_id`。只看到父任务成功还不能开始检索。
3. Worker 调用[嵌入服务](../application/rag/modules/ingest/embedding_service.py)和[索引服务](../application/rag/retrieval/indexing_service.py)。[向量存储](../application/rag/retrieval/vector_store/lancedb_store.py)负责写入与搜索，状态和正文留在 MySQL。
4. [检索服务](../application/rag/modules/retrieval/service.py)限定文档范围、索引状态、模型标识和向量维度，召回候选后按配置重排。即使两个模型的维度相同，编码空间也可能不同。替换适配器后应重新编码全部目标文档。

文件、数据库和队列没有跨系统事务。网关把明确拒绝投递与未收到可靠回执分开处理。遇到回执不确定的 502 时先查任务和对应文档或消息，避免重复写入。详见[入库与检索容量](rag_ingest_retrieval_capacity.md)。

### 提问到保存

| 路径 | 执行位置 | 使用场景 |
| --- | --- | --- |
| 普通异步问答 | 网关保存问题，Worker 消费任务 | 长回答、队列进度、按任务号追查 |
| 普通流式问答 | API 内的后台生成任务 | 限定文档范围并逐步接收正文 |
| Agent 同步或流式 | API 内的路由、工具调用和回答编排 | 需要元数据工具、检索决策或执行记录 |

```mermaid
sequenceDiagram
    participant C as 客户端
    participant G as 网关
    participant A as API
    participant M as 生成任务
    participant D as MySQL
    C->>G: 发送问题
    G->>A: 转发请求和运行标识
    A->>M: 创建或订阅运行
    M-->>C: 经网关发送带编号事件
    C--xG: 连接中断
    M->>D: 同事务保存用户成功状态、回答和引用
    D-->>M: 提交成功
    M-->>A: 记录最终事件和 done
    C->>G: 原运行标识与 Last-Event-ID
    G->>A: 订阅已有运行
    alt 缓冲仍存在
        A-->>C: 只回放游标后的事件
    else 状态已失效
        A-->>C: 返回 error，结束续传
    end
```

图中展示断线后才完成的情况。[普通问答](../application/rag/modules/chat/streaming_service.py)可以在落库前发送正文增量。[Agent](../application/rag/agent/chat_service.py)先发送运行事件，在回答保存成功后返回答案与引用。两种流程都以数据库提交作为 `done` 的前提。[消息存储](../application/rag/modules/messages/repo.py)与[会话读取](../application/rag/modules/sessions/service.py)负责回查。

[普通流](../application/rag/modules/chat/resumable_stream.py)和 [Agent 流](../application/rag/agent/streaming/agent_streaming_service.py)各自维护进程内缓冲。已完成的流默认保留 15 分钟，各自最多 128 个。进程重启或清理后续传会明确失败。多实例下必须把重连送回原进程才可能命中缓存。模型响应、流式协议、回放和持久化的具体验证方法见[API 文档](api.md)。

## 代码变更影响范围

| 改动 | 需要同步的部分 | 首选检查 |
| --- | --- | --- |
| 模型路径、分词模板或适配器 | 训练配置、推理环境、结果元数据 | 小样本编码与加载、固定样本前后对照 |
| 检索前缀、分块、重排 | API、Worker、向量库与评测输入 | 重新建库，核对文档数量、片段和引用 |
| 请求字段或事件 | 网关、FastAPI、[前端服务](../application/frontend/src/services/)、[评测客户端](../evaluation/benchmark_rag.py) | JSON 错误、首帧、断线恢复、终态回查 |
| 表结构 | [初始化及迁移 SQL](../application/db/)、数据访问、[数据库说明](数据库关系.md) | 空库初始化两次，隔离库实际写入和查询 |
| 前端实验视图 | [实验解析器](../application/frontend/src/experiments/)、报告字段和 CSV | 导入原文件、校验缺失值与分母、窄屏操作 |

训练数据、生产请求和浏览器导入相互隔离。工作台的命令预览只生成文本，浏览器不执行服务器命令。业务数据的所有权、凭据管理和长连接资源上限见[网关边界](gateway_auth_rate_limit.md)。
