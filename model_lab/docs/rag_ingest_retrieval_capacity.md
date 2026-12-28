# 文档入库、检索与容量测算

[文档目录](README.md) · [模型部署](model_deployment.md) · [数据库关系](数据库关系.md) · [性能测试](performance_test_guide.md) · [监控指标](monitoring_metrics.md)

容量评估要同时回答两个问题。给定一批文件，多久能完成解析、向量化并允许检索？给定已索引的文档集和用户并发，回答的首段等待与全程耗时是否达标？前者受文件结构、切片数量、编码吞吐和写入速度影响，后者还取决于检索范围、候选规模、上下文长度及推理排队。

```mermaid
flowchart TB
    U[上传文件或网页] --> D[原文文件与 MySQL 文档行]
    D --> P[解析任务]
    P --> C[提取正文与切片]
    C --> M[(MySQL doc_chunks)]
    M --> E[向量化任务]
    E --> V[(LanceDB)]
    V --> I[更新索引元数据与文档状态]
    Q[用户问题] --> F[限定就绪文档与模型]
    I --> F
    F --> B[问题编码]
    B --> S[向量检索]
    V --> S
    S --> H[按切片 ID 补正文]
    M --> H
    H --> R[可选重排与上下文组装]
    R --> A[生成并保存回答与引用]
```

## 从文件到可检索文档

| 环节 | 代码与数据边界 |
| --- | --- |
| 文件 | [Gateway](../application/gateway/src/handlers/DocumentHandler.cc) 的 `POST /v1/documents` 接收 multipart 文件和 `user_id`，落盘、写入文档行、提交解析。Gateway 与 Worker 必须能访问同一路径。内部 `POST /internal/documents/upload` 只负责保存文件 |
| 网页 | `POST /v1/documents/web` 转发至 `/internal/documents/web/ingest`。[网页提取](../application/rag/modules/ingest/web_page_service.py)限制响应为 5 MiB，提取标题和可读正文后生成 Markdown，再校验保存大小 |
| 解析 | [文本提取与切片](../application/rag/modules/ingest/chunking_service.py)支持 MD、TXT、JSON、CSV、PDF、DOCX、XLSX。表格转文本、压缩文件展开、扫描 PDF 缺少文本层，都会让文件字节数与最终可检索字符数差异很大。空正文会报错 |
| 向量化 | [入库服务](../application/rag/modules/ingest/service.py)按 `chunk_index` 读取整份文档，形成文本列表和 $N\times d$ 向量矩阵，检查行数，并写入切片嵌入状态 |
| 索引 | [向量库](../application/rag/retrieval/vector_store/lancedb_store.py)首次写入创建表，后续按 `chunk_id` 合并更新或插入，并删除本批文档已失效的旧向量。随后写 `document_indexes`，更新切片和文档的索引状态 |

`MAX_DOCUMENT_SIZE_BYTES` 默认 104,857,600 字节，即 100 MiB。[网关请求体上限](../application/gateway/src/common/GatewayConfig.cc)由 `GATEWAY_CLIENT_MAX_BODY_SIZE` 控制，模板为 `100M`，还要容纳 multipart 边界、字段和请求体内的文件头。两者配置相同时，接近上限的文件可能先触发请求体限制。对大文件要分别核对反向代理、网关、文件校验和可用内存。

### 两个任务与五项计时

调用 `GET /v1/tasks/{task_id}` 查询[解析任务](../application/rag/tasks/index_tasks.py)。当它成功后，取 `data.meta.embedding_task_id` 继续轮询子任务。子任务成功且 `documents.index_status=indexed` 才进入可用性验证。若派发或向量化失败，先读任务错误和 `documents.error_message`，已保存的切片可用于重建。

| `data.meta.timings_ms` 字段 | 对应工作 |
| --- | --- |
| `text_extract_ms` | 按文件类型读取和提取文本 |
| `chunking_ms` | 规范化、标题识别和切片 |
| `chunk_insert_ms` | 替换原切片并批量写 MySQL |
| `embedding_ms` | 编码整组文档片段，冷启动可能包含首次模型初始化 |
| `index_ms` | 写入 LanceDB 和 MySQL 索引元数据 |

父任务返回前三项，正常交接后的子任务保留五项。单独从已有切片重建索引时只有后两项。`ingest_runtime_ms` 计第二阶段实际执行时间，`ingest_ready_ms` 从文档创建计至索引就绪，包含两阶段排队等额外开销。重建旧文档时后者包含文档年龄，不能据此推算重建耗时。

## 切片数和向量体积

### 固定窗口的估算

[固定窗口](../application/rag/shared/text_chunker.py)先统一换行、压缩连续空行并移除行尾空白。设规范化后非空文本长 $C$ 个字符，窗口 $S$，重叠 $O$，要求 $0\le O<S$。步长为 $S-O$，窗口数为

$$
N_{\rm window}=1+\left\lceil\frac{\max(0,C-S)}{S-O}\right\rceil.
$$

仅含空白的窗口会被跳过。默认 `INGEST_CHUNK_SIZE=800`、`INGEST_CHUNK_OVERLAP=100` 时，10 万字符约 143 段，100 万字符约 1,429 段。长文本经过重叠后的总字符量约按 $S/(S-O)=1.143$ 倍增长，会增加编码工作量和重复命中的机会。

MD、DOCX、PDF 优先按标题组织，长节再按行和段落拆分，尽量保留围栏代码块。缺少可识别标题或其他格式会使用固定窗口。标题策略中的 `chunk_size` 是拆分目标，代码块和过长单行可能超出该长度。`overlap` 只在固定窗口生效。

### 本地切片实测

在项目根目录运行以下只读实验，无需模型或数据库。测试文件 [merged.md](../tests/data/merged.md) 为 223,423 字节，提取正文 150,271 字符，规范化后 150,019 字符。

```bash
python - <<'PY'
from pathlib import Path
from application.rag.modules.ingest.chunking_service import chunk_text_by_title, extract_text_from_document
from application.rag.shared.text_chunker import normalize_text, simple_chunk_text

path = Path("tests/data/merged.md")
text = extract_text_from_document(str(path), path.name)
print(path.stat().st_size, len(text), len(normalize_text(text)))
for name, chunks in (
    ("simple", simple_chunk_text(text, chunk_size=800, overlap=100)),
    ("title", chunk_text_by_title(text, path.name, chunk_size=800, overlap=100)),
):
    lengths = list(map(len, chunks))
    print(name, len(lengths), sum(lengths), max(lengths), sum(n > 800 for n in lengths))
PY
```

| 策略 | 切片数 | 切片总字符 | 最长片段 | 超过 800 字符 | 按 896 维估算的向量 MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| 固定窗口 | 215 | 171,210 | 800 | 0 | 0.735 |
| 标题优先 | 522 | 148,901 | 2,851 | 24 | 1.784 |

标题策略切出了约 2.43 倍的片段，但总字符量更小。它会增加向量行数和数据库行数，实际编码速度还取决于序列长度、填充和批量大小。最后一列仅按维度推算。对同一问题的词法命中及内容差异见[单文档切片与召回](model_evaluation.md#单文档切片与召回)。

### 向量体积与内存峰值

每个 float32 分量占 4 字节，$N$ 条 $d$ 维向量的原始体积约为 $4Nd$ 字节。512 维用于对照，896 维来自[历史 KaLM 实验](retrieval_training.md)。实际 $d$ 查 `document_indexes.dimension` 和向量表。下表仅估算浮点数组，1 MiB 为 $2^{20}$ 字节。

| 向量数 | 512 维 MiB | 896 维 MiB |
| ---: | ---: | ---: |
| 10,000 | 19.53 | 34.18 |
| 100,000 | 195.31 | 341.80 |
| 1,000,000 | 1,953.13 | 3,417.97 |

磁盘预算还应包含原文、MySQL 正文和索引、向量元数据、历史版本及备份。Worker 内存可能同时持有全部切片、Python 对象、NumPy 数组、转换后的向量列表和模型。多个并发任务会叠加这些开销。

[嵌入服务](../application/rag/modules/ingest/embedding_service.py)的本地 `sentence_transformers` 和 `kalm_local` 用 `EMBEDDING_BATCH_SIZE` 控制模型编码批量，默认 32。它没有限制一次从 MySQL 取出的行数。`openai_compatible` 将本次文本列表一次送到 `/embeddings`，还需实测远端单请求数量、token 和超时限制。KaLM 当前单序列长度为 256 token，长片段有截断风险。`doc_chunks.tokens_est` 按词或字符估计，精确预算需用对应模型的分词器复核。

## 从候选到首段回答

1. **限制范围。** [检索服务](../application/rag/modules/retrieval/service.py)合并 `doc_id` 与 `doc_ids` 并去重。独立搜索的 `doc_ids` 最多 100 项。未指定文档时，按创建时间与 ID 倒序查最近至多 1,000 份已索引且模型匹配的 LanceDB 文档。普通问答和 Agent 使用会话所属用户。内部独立搜索传入 `user_id` 才按该用户过滤，省略时允许全局查找。部署端还需鉴权和绑定用户。
2. **编码与召回。** 显式文档会校验索引状态、类型、嵌入模型和维度。即便维度相同，模型、前缀或归一化变化也会改变向量空间，应按[模型部署](model_deployment.md)隔离表并重建。查询按 `status='indexed'` 和文档 ID 过滤，以余弦距离 $D$ 排序。有效距离对应的 `lancedb_score=1/(1+D)`，该分数与原始余弦相似度尺度不同。
3. **回表与重排。** LanceDB 返回切片 ID 和向量得分，MySQL 补正文。`metrics.lancedb_ms` 包含两者。对比 `lancedb_candidate_count` 和 `mysql_hydrated_candidate_count`，可发现无法补齐的候选。[CrossEncoder](../application/rag/modules/retrieval/reranker_service.py)按问题与片段对打分，先按 `rerank_score` 降序，再按原召回分数降序。`original_rank` 可对照最终 `rank`。启用 `RERANK_FALLBACK_TO_RECALL` 时模型执行异常可退回召回顺序，检查 `metrics.rerank.used` 与 `fallback`。
4. **上下文与生成。** [上下文组装](../application/rag/modules/retrieval/context_assembler.py)截取每段前 `CHAT_MAX_CHUNK_CHARS` 个字符，默认 1,000，超长时追加省略标记。去空、按可见文本去重后再编号。首段的召回分数低于 `CHAT_MIN_RETRIEVAL_SCORE` 会标记 `low_confidence`，仍保留证据。提示词还包括系统指令、历史与问题，须为输出预留 token。

设最终需要 $K$ 条结果。内部 `POST /internal/search` 的 `top_k` 范围为 1 至 100，默认值由 `RETRIEVAL_RERANK_TOP_K` 控制，模板为 5。启用重排时请求候选数为 $\max(K,\text{RETRIEVAL\_DENSE\_TOP\_K})$，模板为 50。关闭重排时只取 $K$ 条。实际返回量还受符合条件的向量数、回表和去重影响。

全量精确扫描 $M$ 条向量的距离计算量随 $Md$ 增长。项目未主动创建近似检索索引。缩小最终 $K$ 可以压缩上下文，但保持候选数不变时仍要重排同样多的文本对。应分别记录 `embedding_ms`、`lancedb_ms`、`rerank_ms`、`retrieval_ms` 与首段时延，再决定优化哪一环。

## 核查容量与一致性

以下命令适用于可信内部环境，将 `doc_id` 换为实际文档。只读检查会扫描元数据，大表上请控制频率。

```bash
api=${PYTHON_BASE_URL:-http://127.0.0.1:8000}
doc_id=12
curl -fsS "$api/internal/lancedb/capacity?document_sample_limit=10" | python -m json.tool
curl -fsS "$api/internal/lancedb/status?doc_id=$doc_id" | python -m json.tool
```

- `capacity` 分批扫描向量表的文档与状态列，`document_sample_limit` 只限制 `top_documents` 的返回条数。`row_count`、`dimension`、`status_counts` 对应当前表，`disk_bytes` 是向量库目录总大小，可包括其他表。
- [单文档诊断](../application/rag/modules/retrieval/lancedb_service.py)比较 MySQL 与 LanceDB 的切片 ID 集合。检查 `health.reasons`、`consistency.missing_vector_count` 和 `orphan_vector_count`，异常 ID 各最多展示 100 个。还要核对期望切片数与向量行数，集合比较无法区分重复行。未传 `doc_id` 的 `status` 只按表是否存在判定健康。
- 缺失向量可在确认模型与切片版本后，通过 `POST /internal/lancedb/documents/{doc_id}/rebuild` 提交重建。孤立向量可先用 `POST /internal/lancedb/orphans/cleanup` 和 `{"dry_run":true,"limit":10000}` 预览，扫描上限可能遗漏其他行。执行写操作前应暂停冲突写入，并备份原文件、MySQL 和对应向量库。`/internal/lancedb/backup` 与 `/internal/lancedb/restore` 仅覆盖向量库目录。

## 用实测确定可承载的并发

[历史推理服务实测](model_evaluation.md#性能矩阵)中，双 RTX 3090 运行 Qwen3.5-27B-FP8，每档 20 次，输入 1,031 token、输出 256 token。并发从 4 到 8，总吞吐从 32.66 增至 50.12 token/s，首 token P95 从 4.24 增至 8.72 秒。吞吐提升约 53%，尾部首段等待超过原来的两倍。这组数据只覆盖直连生成服务，应用还要承担检索、排队、持久化和传输。

按照[应用压测指南](performance_test_guide.md)先分离冷启动和预热，再固定模型、文档范围和问题集。分别改变文档体量、并发、候选数与最终 K，每次只调整一个变量。记录队列能否回落、稳定吞吐、错误率、首段与全程 P95、峰值内存及[证据质量](rag_evaluation_roadmap.md)。以多次复测同时满足这些目标的负载作为容量依据。
