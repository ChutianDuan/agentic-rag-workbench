# 历史实验与工程复盘

[文档目录](README.md) · [项目架构](architecture.md) · [检索微调](retrieval_training.md) · [RAG 评估](rag_evaluation_roadmap.md)

这份记录保留三类证据。检索实验有逐条结果，可离线复核。Agent 联调只保留了当时的测试摘要，运行编号只在原数据库中有意义。代码审查记录了当时提出的问题，可按下文链接核查现有实现。部署和验收请按[项目首页](../README.md)操作。

## 1. 为什么两份 KALM LoRA 报告的结论不同

早期复盘同时介绍了两轮训练，却只列出**第一阶段**的评估结果。两份归档的 `lora` 字段指向不同检查点。默认在 `assets/reports/retrieval/` 下查找报告。若设置了 `MODEL_ASSETS_DIR`，脚本会按[项目路径配置](../project_paths.py)从指定资产目录下的 `reports/retrieval/` 读取。

| 报告 | 字段与训练阶段 | 首位命中数 | 前十命中数 |
| --- | --- | ---: | ---: |
| 两份报告 | `base`，KALM 基座 | 1,260 | 1,696 |
| `triplet_only_eval/compare_summary.json` | `lora`，对应复测中的 `stage1` | 1,420 | 1,652 |
| `retrieval_recheck_20261211/compare_summary.json` | `lora`，第二阶段 | 1,528 | 1,706 |

2026 年 12 月 11 日的复测覆盖 1,727 条查询和 3,445 篇去重候选。对照早期报告和复测报告，基座与第一阶段的 5 项三元组指标、9 项候选池指标分别一致。按查询对齐两批明细，正例 ID 和前十名文档 ID 顺序也全部一致。这个核对只涉及报告中的结果，无法据此判断权重文件逐字节相同。

**如何理解“首位更准、前十更差”**。第一阶段相对基座净增 160 次首位命中，却净少 44 次前十命中。若重排器只读取前十名，候选池外的正例就没有机会再被选中。第二阶段相对基座净增 10 次前十命中。两阶段的三元组准确率同为 0.910828，只看这个分数会漏掉候选排序的变化。

这里每条查询只有一个 BM25 弱监督正例，验证集还参与了检查点选择。要判断上线收益，应固定切片、候选数量和重排设置，在独立标注的问题集上核对答案及引用。训练参数、挖掘阈值的历史差异、完整指标及换模型后的索引重建见[检索微调指南](retrieval_training.md)。

### 只读复核两批结果

在项目根目录运行以下脚本。只需 Python 标准库和上述两批本地报告，不加载模型。明细只保留前十名，脚本要求汇总指标相等，逐条只比较正例和排名。

```bash
python - <<'PY'
import json
from project_paths import ASSETS_DIR

root = ASSETS_DIR / "reports/retrieval"
old = root / "triplet_only_eval"
new = root / "retrieval_recheck_20261211"

def summary(folder):
    return json.loads((folder / "compare_summary.json").read_text(encoding="utf-8"))

def rankings(folder, model):
    rows = {}
    path = folder / f"{model}_pseudo_retrieval_details.jsonl"
    with path.open(encoding="utf-8") as src:
        for row in map(json.loads, src):
            ids = [item["docid"] for item in row["topk"]]
            assert len(ids) == 10 and row["query"] not in rows
            rows[row["query"]] = (row["positive_docids"], ids)
    return rows

a, b = summary(old), summary(new)
for before, after in [("base", "base"), ("lora", "stage1")]:
    for group in ["triplet_level", "pseudo_retrieval"]:
        assert a[group][before] == b[group][after]
    assert rankings(old, before) == rankings(new, after)

for model in ["base", "stage1", "lora"]:
    rows = rankings(new, model)
    assert len(rows) == b["evaluation"]["num_queries"] == 1727
    hits = [sum(bool(set(pos).intersection(ids[:k])) for pos, ids in rows.values())
            for k in [1, 10]]
    print(model, *hits)
PY
```

## 2. Agent 最小闭环的四个场景

初次联调于 2026 年 5 月 27 日，记录更新至 7 月 1 日。现场使用远端 `mimo-v2.5-pro`，API 和网关健康检查通过，库中已有完成索引的文档。现场禁止自动下载缺失的重排权重，并允许按召回顺序返回。仅凭这轮成功记录无法确认重排模型实际参与了计算。

| 历史运行编号 | 场景与方式 | 步数 | 运行记录 |
| --- | --- | ---: | --- |
| 8 | 通过接口提问“根据项目文档总结系统架构” | 2 | `knowledge_search` 成功返回 10 条，决策为 `tool_call → final_answer` |
| 9 | 通过接口发送“你好” | 1 | 直接给出最终回答，无工具调用 |
| 10 | 通过接口提问“文档里有没有区块链支付模块？” | 2 | 检索调用成功，回答明确说明未找到相关文档 |
| 11 | 在真实编排器和数据库中使用受控失败工具 | 2 | 工具记为 `FAILED`，错误为 `knowledge_search timeout`，随后给出降级说明 |

四个运行都以 `SUCCESS` 结束。运行 11 说明必须分别看运行状态、工具状态和回答内容。超时由测试工具模拟，不能据此推断真实服务当时发生了超时。运行 10 的现场摘要没有返回条数，`data.total=0` 来自单独的自动化测试桩。

当时聚焦编排、追踪、检索工具、流式处理和 API 的五个测试文件共通过 22 项，前端类型检查与启动脚本语法检查也通过。全量 Python 测试因环境缺少 NumPy 在收集阶段中断。该记录不涵盖当前版本的全量测试、高并发 SSE 或业务问答准确率。

### 后续实现如何改变解读

- **6 月 28 日的工具约束。** 工具执行前校验入参，执行时应用独立超时，结果按 `ok`、`error`、`data` 记录。运行记录保留 Agent 与提示词版本、用量汇总，工具调用保留错误和结果。可沿[运行、步骤与工具调用的表关系](数据库关系.md)核对失败和降级过程。
- **7 月 1 日的检索路由。** 后端增加回答前的强制检索，后续自动化测试记录 `forced_tool_call`。这解释了为何今天重放运行 8 的问题，决策名称可能不同。现有[意图路由](../application/rag/agent/intent_router.py)先识别明确的证据需求，歧义问题可交给分类模型。通用技术词本身不足以证明需要查知识库。
- **步骤预算。** [执行循环](../application/rag/agent/agent_runner.py)将强制检索记作第 0 步，计入[默认 3 步的预算](../application/rag/agent/orchestration_config.py)。一个模型决策可调用多个工具，耗尽预算后还可进行一次禁用工具的最终回答。复查时要区分模型决策、工具次数与最终收尾。

## 3. 从代码审查意见到验收证据

2026 年 5 月 11 日的审查以 RAG 应用为主，7 月 13 日整理过一次。表中把当时的风险与当前可查的证据对应起来，避免把已补齐的功能继续列为缺口。

| 早期问题 | 当前核查位置与适用边界 |
| --- | --- |
| 异步与流式问答的参数校验容易分叉 | [共享校验](../application/rag/modules/chat/validation.py)与[回归测试](../tests/test_chat_validation.py)约束两条路径。普通问答通过[同一写入事务](../application/rag/modules/chat/repo.py)保存回答和引用，写入成功后才能发送 `done` |
| 客户端断开后可能重复生成 | [普通问答续传测试](../tests/test_chat_resumable_stream.py)与 [Agent 流式测试](../tests/test_agent_streaming_service.py)覆盖带编号的事件流。断开后后台继续生成，客户端以 `Last-Event-ID` 请求后续事件。进程内缓存过期后应明确失败，持久化的回答无法还原完整事件序列 |
| 网关缺少自动化验证和历史查询 | [网关测试定义](../application/gateway/CMakeLists.txt)已包含契约、Unix 上传、具备 Python 时的 HTTP 流与 Agent 测试。[路由](../application/gateway/src/GatewayRoutes.cc)支持按用户列会话、查询会话消息、按运行编号查详情与步骤。按编号查询无法直接枚举全部历史运行 |
| 逐文档加载向量索引放大 I/O | 在线召回改用 LanceDB，按 `chunk_id` 从 MySQL 取正文。[维护接口](../application/rag/api/v1/routers/retrieval_router.py)覆盖孤立向量清理、备份、恢复和按文档重建。切换向量模型仍需重建并验证索引，恢复时间需结合[实际数据规模](rag_ingest_retrieval_capacity.md)测量 |
| SSE 活跃连接占用线程 | [网关流处理](../application/gateway/src/handlers/StreamChatHandler.cc)仍按流创建线程并调用[阻塞式上游客户端](../application/gateway/src/clients/PythonSSEClient.cc)。`GATEWAY_MAX_STREAMS` 限制活跃流数。容量结论还需要[并发实测](performance_test_guide.md)，尤其要观察慢客户端、断线回收与线程数 |

## 4. 原始图像

三张 PNG 按原分辨率保存，图中的旧目录、端口、菜单及数据只反映各自的版本。

| 原图 | 可以观察什么 |
| --- | --- |
| [早期问答工作台](images/archive/项目运行前端界面.png) | 2026 年 4 月 25 日的对话记录、文档范围、回答下方的引用和右侧检索命中 |
| [Agent 工作台概览](images/archive/rag-workbench-overview.png) | 无文档、无会话时的执行流程、重排信息与追踪面板。图上的候选文档处于等待上传状态 |
| [RAG Gateway Stack 架构图](images/archive/architecture-overview.png) | 入库、普通 RAG 与 Agent 如何共用网关、存储和检索。当前模块与目录见[项目架构](architecture.md) |
