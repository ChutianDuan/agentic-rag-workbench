# 模型评估与服务性能

[项目首页](../README.md) · [文档目录](README.md) · [评估源码](../evaluation/) · [应用压测](performance_test_guide.md)

一次请求成功结束，无法证明模型给出了正确答案。建议先在固定提示词上测服务延迟，再验证长文本取值和推理质量，最后接入检索与网关。下文给出三类指标各自的分母、复现步骤和原始实验边界。

[选择入口](#选择入口) · [离线验证](#离线验证) · [配置客户端](#配置客户端) · [单文档切片与召回](#单文档切片与召回) · [性能矩阵](#性能矩阵) · [长文本取值](#长文本取值) · [配对推理题](#配对推理题) · [历史实验](#历史实验) · [接入应用](#接入应用)

## 选择入口

| 问题 | 在 `model_lab/` 下执行 | 依赖与结果 |
| --- | --- | --- |
| 固定提示词的流式与非流式响应有多快 | `python -m evaluation.benchmark_chat` | OpenAI 兼容的 `/chat/completions`，输出 JSON 到文件和标准输出 |
| 长度、并发、生成速度和显存如何相互影响 | `python -m evaluation.benchmark_vllm` | vLLM 的 `/tokenize` 与流式生成。默认写 JSON，完整矩阵另写 Markdown |
| 更长的检索上下文是否影响字段提取 | `python -m evaluation.context_ttft` | 串行模拟长上下文，写 JSON 和 Markdown |
| 成对扰动前后，模型能否稳定答对 | `python -m evaluation.benchmark_kk` | K&K 逻辑题。写逐题 JSON、Markdown 和运行中的 JSONL 断点 |
| 如何选择标题切片或固定窗口 | `python -m evaluation.benchmark_chunking` | 单文档 BM25，按需启用 FAISS、RRF、重排和生成。写 JSON |
| 微调是否改善检索或分流 | [检索训练与评估](retrieval_training.md) · [小模型分流](intent_training.md) | 分别检查排名、成对准确率、分类混淆矩阵和误分代价 |
| 加入检索、队列和持久化后的体验如何 | `python -m evaluation.benchmark_rag` | 连接 Gateway 与 FastAPI，会写入业务记录，输出 JSON 到文件和标准输出 |

```mermaid
flowchart TB
    A[性能矩阵] --> D[共享流式客户端]
    K[固定提示词的流式对照] --> D
    B[长文本取值] --> D
    C[K&K 配对题] --> D
    D --> E[vLLM 服务]
    E --> F[解析首个输出与首个正文]
    F --> G[按成功请求统计时延]
    F --> H[取值与严格 JSON 评分]
    I[服务端计数器与本机 GPU 采样] --> G
    G --> J[独立实验目录]
    H --> J
```

## 离线验证

Python 3.10 及以上可运行评估客户端。固定提示词测试、性能矩阵、长文本取值和 K&K 离线评分只用标准库。K&K 的官方数据加载使用 `huggingface_hub`，应用压测使用 `requests`。已有项目 API 开发环境时可直接跑测试。单独准备评估环境时安装[评估依赖](../evaluation/requirements.txt)及 pytest，vLLM 推理服务仍使用单独环境。

```bash
python -m pip install -r evaluation/requirements.txt pytest
python -m pytest -q tests/evaluation
python -m compileall -q evaluation tests/evaluation
```

[本地 HTTP 测试](../tests/evaluation/test_benchmark_cli.py)在回环地址的临时端口提供模拟响应，覆盖模型发现、提示校准、并发、断流、可选用量字段被拒及 K&K 断点续跑。[混合召回测试](../tests/evaluation/test_benchmark_chunking.py)在安装可选依赖后使用真实 FAISS 和模拟的嵌入、生成接口。单元测试还覆盖分位数、监控计数器重置、格式错误、空分组、网关响应解包和入库任务交接。测试不需要权重、第三方推理服务或业务数据库，延迟不能作为机器性能成绩。

## 配置客户端

以下命令假设生成服务已按[环境说明](environment.md)启动。应用内部 API 默认使用 8000 端口，vLLM 客户端统一默认访问 `http://127.0.0.1:9000`。历史 Qwen 和 NLP 实验曾在独立环境使用 8000，复现时按实际端口设置。这些命令解析参数时读取当前进程环境。只有切片实验的可选应用模块还会读取 `model_lab/.env` 中的嵌入和重排配置。

```bash
export VLLM_BASE_URL=http://127.0.0.1:9000
python -m evaluation.benchmark_chat --help
python -m evaluation.benchmark_vllm --help
python -m evaluation.context_ttft --help
python -m evaluation.benchmark_kk --help
python -m evaluation.benchmark_chunking --help
python -m evaluation.benchmark_rag --help
```

| 参数 | `benchmark_vllm`、`context_ttft`、`benchmark_kk` | `benchmark_chat` |
| --- | --- | --- |
| 服务地址 | `--base-url` → `VLLM_BASE_URL` → 本机 `VLLM_PORT`（默认 9000）。接受服务根、`/v1` 或完整 `/v1/chat/completions` | `--base-url` 优先。显式设置 `LLM_PROVIDER=api` 时读取 `LLM_BASE_URL`，`local` 时使用 vLLM 地址 |
| 模型 | `--model` → 匹配地址的 `VLLM_SERVED_MODEL_NAME` → `/v1/models` 首个 ID | `--model` 优先，否则读取所选服务的 `VLLM_SERVED_MODEL_NAME` 或 `LLM_MODEL`，缺失时报错 |
| 鉴权 | `--api-key` 优先，否则仅匹配的 vLLM 地址使用 `VLLM_API_KEY` | `--api-key` 优先，否则按目标地址使用 `VLLM_API_KEY` 或 `LLM_API_KEY` |

未设置 `LLM_PROVIDER` 时，独立的 `benchmark_chat` 依次尝试 `VLLM_BASE_URL`、`LLM_BASE_URL`、本机 vLLM。两个目标同址时使用选中提供商的凭据。其他 vLLM 专项命令与切片实验的 `--answers` 使用表中第二列的规则。API 与本地模型的环境配置见[模型部署](model_deployment.md)。

优先通过受控环境传入密钥，避免放入命令行、URL 或报告。显式覆盖到未匹配的地址时，模型名和环境令牌均不随旧地址转移。若手工指定 `--api-key`，该令牌将用于本次选择的地址。共享客户端发送 `Authorization: Bearer …`，地址中禁止嵌入用户凭据、查询参数和片段。回环地址不经过环境代理。若服务公开多个模型，显式指定 ID 可避免顺序变化。

[公共工具](../evaluation/common.py)为每次运行生成 `runs/evaluation/<UTC 时间戳>-<随机后缀>/`。六个入口的默认文件名分别为 `chat.json`、`vllm.json`、`context_ttft.json`、`kk.json`、`chunking.json`、`rag.json`，都可用 `--output` 指定 JSON 文件。Markdown 默认与 JSON 同名。完整矩阵和 K&K 还支持 `--markdown-output`，只有显式指定 `--overwrite` 才会替换已有报告。建议为每次实验保留单独目录。报告可能包含题目 ID、模型原始输出及服务地址，共享前请检查内容。

## 单文档切片与召回

[切片对照入口](../evaluation/benchmark_chunking.py)复用[入库文本提取与按标题切片](../application/rag/modules/ingest/chunking_service.py)和[固定字符窗口](../application/rag/shared/text_chunker.py)，直接读取本地文件。默认只做词法召回，用 Markdown、TXT 验证时只需标准库，无需上传或创建数据库记录。

```bash
python -m evaluation.benchmark_chunking \
  --file tests/data/merged.md --query "智能指针所有权" \
  --strategy both --chunk-size 800 --overlap 100 --top-k 3
```

`title` 识别 Markdown、DOCX、PDF 的标题并优先保留段落和代码块。无标题或不支持标题识别的格式回退到固定窗口。`simple` 按字符切片，下一次起点前移 `overlap` 个字符。两种策略都校验 $0\leq overlap < chunk\_size$。标题分块里代码块和过长行可能超过给定字符数，重叠只适用于固定窗口。片段编号从 0 开始，在各自策略内有效。

**本轮离线实测**使用上面的命令和 [merged.md](../tests/data/merged.md) 的 150,271 个字符。每组取前 3 个 BM25 命中。

| 策略 | 片段总数 | Top 3 片段编号 | 首条长度 | 首条内容 |
| --- | ---: | --- | ---: | --- |
| `title` | 522 | 27、26、40 | 140 | 智能指针与所有权章节标题及关键词 |
| `simple` | 215 | 8、10、44 | 800 | 上一节尾部和智能指针相关内容 |

两组的文档频率和平均片段长度不同，分值不能直接横比。标题首条的关键词集中，但第 40 片段才有选择所有权方式的总结。判断是否改进应先按问题标注支持答案的内容，再分别定位各切片策略中的相关片段。

[召回实现](../evaluation/chunk_recall.py)把连续英文和数字作为词，中文同时使用单字和相邻双字。BM25 与[检索训练的基本公式](retrieval_training.md)相同，此处重复查询词按频率加权，默认 `--bm25-k1 1.5 --bm25-b 0.75`。启用 `--hybrid` 后，同一查询只嵌入一次，各策略分别为文档片段生成向量。FAISS `IndexFlatIP` 使用精确内积，向量归一化后等于余弦相似度。RRF 只融合两个榜单中片段的排名，从 1 开始。

$$
\operatorname{RRF}(d)=\sum_{s\in\{\mathrm{BM25},\mathrm{FAISS}\},\,d\in s}
\frac{1}{k+\operatorname{rank}_s(d)}
$$

默认 `--rrf-k 60`。同分先比较 BM25 分数，再比较内积。在线 RAG 始终从 LanceDB 召回，离线实验只在内存构建独立索引。要运行可选项，安装[独立依赖](../evaluation/requirements-chunking.txt)，按[嵌入配置](retrieval_training.md#8-将检索适配器接入-rag)准备本地模型或明确指定的服务。

```bash
python -m pip install -r evaluation/requirements-chunking.txt
HF_HUB_OFFLINE=1 EMBEDDING_DEVICE=cpu python -m evaluation.benchmark_chunking \
  --file tests/data/merged.md --query "智能指针所有权" --hybrid --save-index
```

- `--save-index` 只对混合召回有效，在 JSON 旁创建 `<报告主名>_indexes/`，保存每种策略的 `.faiss` 和按行号映射的完整文本数组 `.json`。报告和目录都拒绝覆盖。默认只保存命中的正文与排名。
- `--rerank` 复用应用的 CrossEncoder，对已选出的前 K 条重新排序。查看 `strategies.<策略>.rerank.meta.used`。已命中却回退原顺序时退出码为 1。`RERANK_FALLBACK_TO_RECALL=false` 会让重排失败直接中止实验。
- `--answers` 按上节 vLLM 配置给每种策略发送一次非流式生成请求，保存正文、用量、估算值与结束原因。`--hybrid` 选择远端嵌入时会发送查询和文档片段，`--answers` 还会发送命中内容。仅使用允许该服务处理的资料。

## 性能矩阵

### 分离服务与网络开销

[固定提示词测试](../evaluation/benchmark_chat.py)直接测模型 API。将下例的 `local-llm` 换成真实服务名。`--requests` 按模式计数，以下命令总共发出四次请求。

```bash
python -m evaluation.benchmark_chat --model local-llm \
  --mode both --requests 2 --concurrency 1 --max-tokens 16
```

`both` 先串行执行非流式与流式两个阶段，各阶段内部的并发数由 `--concurrency` 决定。`phases[].requests_per_second` 用该阶段的成功请求数除以墙钟时间。只有流式阶段能计算首个输出、首个正文及解码速度。响应没有正文会计入 `summary.failed_requests`，没有用量时不估算 token 数。若只需流式结果，使用 `--mode stream`。

### 校准长度后做小规模交叉测试

```bash
python -m evaluation.benchmark_vllm \
  --context-lengths 128,512 --concurrencies 1,2 \
  --requests-per-case 2 --output-tokens 16 \
  --top-logprobs 3 --top-token-positions 2
```

[矩阵入口](../evaluation/benchmark_vllm.py)检查 `/health`、`/v1/models`、`/version`，再调用 `/tokenize`。`calibrate_prompt` 先倍增填充段落，找到包围目标长度的区间，再二分取相邻长度中最接近的一档。一次运行中各档共享已测的分词计数。JSON 同时记录目标和校准长度，真正比较时还要核对返回的 `usage.prompt_tokens`。每组有两个请求，共八次计量，默认另有一次预热。若服务不返回候选概率，传入 `--top-logprobs 0`。

以 `--ignore-eos` 指定固定输出时，只有提供有效用量且实际输出达到预算才满足 `output_token_target_met`。默认测量关闭 thinking，可用 `--enable-thinking` 单独比较。每个独立请求有不同的 `cache_salt`，避免将重复前缀带来的收益误算成普通请求速度。

### 固定完整矩阵

下列命令用于已确认上下文长度与硬件容量的环境。完整模式固定贪心解码、忽略 EOS、关闭 thinking 和 logprobs，使用自己的输入、并发、预热与输出计划。自定义档位请使用上一节的命令。

```bash
python -m evaluation.benchmark_vllm --full-report --gpu-indices 4,5
```

| 子集 | 目标输入 → 每次输出 token | 计量数 |
| --- | --- | ---: |
| 首 token 延迟 | 100、1024、4096、8192、16384、32768 → 8 | 6 × 10 |
| 生成速度 | 100 → 128、1024 → 512、8192 → 1024 | 3 × 3 |
| 并发 | 并发 1、2、4、8，1024 → 256 | 4 × 20 |
| 上下文边界 | 32768、49152、65536 → 128 | 3 × 3 |
| 多轮对话 | 保留历史，重新测量累计输入，每轮输出 128 | 10 |

满额为 **168 次计量和 1 次预热**。服务须为最长档的输入和输出合计留出空间。报告中的最大已验证输入要求该档连续三次成功，每次的 `usage.prompt_tokens` 均与校准值一致，且满足输出预算。若两种计数不一致，检查 `input_calibration_match_count` 和失败记录，排查服务端截断或模板差异。若超出 `max_model_len` 则记录失败。多轮共享同一个 salt，前缀复用可能使后续轮次的延迟不随输入单调上升。

[监控实现](../evaluation/monitoring.py)在每个场景开始、结束及运行中采样 `/metrics`。`--monitor-interval` 默认 0.2 秒。仅显式传入 `--gpu-indices` 时采集**评估客户端所在机器**的 `nvidia-smi`，参数是物理编号。跨机器测服务时省略该参数。Prometheus 的累计计数器按区间差值计算，计数器回退或字段缺失时对应值为空。服务端指标也可能包含他人的并发流量，应保留隔离条件和错误记录。

### 从流式事件推导指标

[流式客户端](../evaluation/client.py)使用单调高精度时钟。令 $t_0$ 为客户端发起请求的时刻，$t_1$ 和 $t_n$ 为首末非空推理或正文片段的到达时刻，$t_c$ 为首个非空正文片段，$t_d$ 为收到 `[DONE]` 的时刻。令 $N$ 为服务返回的输出 token 数，$T$ 为该组请求的总墙钟时间。

| 指标 | 计算 | 注意事项 |
| --- | --- | --- |
| TTFT | $t_1-t_0$ | 跳过心跳、角色和空片段，可先收到推理 |
| TTFC | $t_c-t_0$ | 只显示正文的 UI 更应关注此值。无正文时缺失 |
| TPOT | $(t_n-t_1)/(N-1)$ | 仅在用量可用、$N>1$ 且观察到多个输出事件时计算 |
| E2E | $t_d-t_0$ | 不包含连接关闭和报告写入 |
| 客户端解码速度 | $(N-1)/(t_d-t_1)$ | 与首末片段间隔的倒数有差异 |
| 总输出吞吐 | $\sum_{i\in S}N_i/T$ | $S$ 只含成功请求。核对 `usage_available_count`，缺失用量会低估吞吐 |
| 服务端 Prefill、Decode 速度 | 未缓存输入 token 增量 / Prefill 时间增量，生成 token 增量 / Decode 时间增量 | 对照队列、缓存、批处理与客户端时延，不应直接等同于并发总吞吐 |

矩阵 JSON 用秒，K&K JSON 的时延用毫秒。分位数按排序样本的 $(n-1)p$ 位置线性插值，只使用成功且对应字段有效的样本。只有 3 到 20 个样本时，P99 接近该组最大值。一个 SSE 片段可合并多个 token，因此 TPOT 仅是客户端估计。服务端错误事件、非法 JSON 和缺少 `[DONE]` 的流都会计为失败。

## 长文本取值

```bash
python -m evaluation.context_ttft \
  --context-repeats 20,40,60,80,100 --stream-repeat 3 --max-tokens 512
```

[长文本脚本](../evaluation/context_ttft.py)在每档中间插入 `needle_value`，要求只输出该字段。`--context-repeats` 是合成知识片段数，每档提示词可用 `prompt_chars` 和 `usage.prompt_tokens` 分别核对字符与 token。每档复用相同提示词，可能命中前缀缓存。脚本保留服务端默认的推理模板配置。对于明确拒绝 `stream_options` 的 400 或 422 响应，仅重试一次且不请求用量。鉴权错误不会触发这种重试。

- `success_rate` 的分母为本档请求数，`needle_hit_rate` 与 `needle_exact_rate` 的分母为成功请求数。
- `needle_hit` 延续原实验的正文子串检查。`needle_exact` 进一步要求去掉首尾空白后恰好等于目标值。保留推理或解释可能只通过前者。
- `summary[].ttft_seconds` 和 `summary[].ttfc_seconds` 的定义与上表一致，`latency_seconds` 为端到端耗时，`chars_per_second` 为正文字数除以端到端耗时。JSON 只保留前 500 个正文字符，匹配用完整正文。

## 配对推理题

### 复现采样与续跑

[数据加载](../evaluation/kk_data.py)使用两个 K&K 数据集的 `test` 切分。默认固定在下表的历史版本，仅从 Hugging Face 本地缓存读取。`--hf-cache-dir` 指向 hub 缓存根目录。已有缓存时无需下载。仅在明确允许联网获取数据时，将 `HF_HUB_OFFLINE` 显式设为 `0`。更换版本可用 `--clean-revision` 与 `--perturbed-revision`，离线时需要完整的 40 位提交号。

| 数据集 | 本次保留的版本 |
| --- | --- |
| `K-and-K/knights-and-knaves` | `2f68547989981b1af37cb3dde5fdefa847aa8619` |
| `K-and-K/perturbed-knights-and-knaves` | `bc7ee75a15ee8196ccbdb7df3ab46284340412e2` |

`smoke` 也会请求 100 次。`standard` 依人数 2 至 8 分别抽取 15、15、14、14、14、14、14 道共享 ID 的原题，每题配六种扰动，共 700 次。`full` 覆盖所有文件中的行，若每份都是 100 行则共 4900 次。以下标准档在历史设备上耗时约 5 小时 14 分钟，先确认服务可用、数据和时间预算。

```bash
mkdir -p runs/evaluation
run_dir=$(mktemp -d "runs/evaluation/kk-XXXXXXXX")
export HF_HUB_OFFLINE=1
python -m evaluation.benchmark_kk \
  --profile standard --concurrency 8 --seed 42 --max-tokens 2048 \
  --output "$run_dir/kk.json"
```

[执行入口](../evaluation/benchmark_kk.py)只把题面 `quiz` 放入问题模板，不把标准解和解析发送给模型。默认开启 thinking、温度 0、`top_p=1`。推理和正文共享 `max_tokens`。研究预算影响时，保持同样选样和种子，在新目录单独增加预算或使用 `--disable-thinking`。

中断后可保持服务地址、模型、提示模板、超时与生成参数、数据版本和输出路径一致，在原命令末尾追加 `--resume`。程序校验 `kk.partial.jsonl` 中的运行签名和有序样本 ID，只跳过已写入断点的题。缺少相关信息或签名不一致时，程序会拒绝恢复。并发时，已完成但尚未按序落盘的请求可能重发。成功写出两份报告后删除该临时断点。`execution.resumed_request_count` 给出复用的记录数，`execution.wall_seconds` 只计这一次调用的请求阶段。中途失败的报告用 `.failed.json` 和 `.failed.md`，原输出路径仍可用于恢复。

### 评分规则

[评分实现](../evaluation/kk_scoring.py)只解析正文，严格要求 JSON 对象、唯一且完整的人名和 `knight`、`knave` 两种小写角色。代码围栏、重复字段、额外解释都使整题无效。逐人指标在能解析名字与角色时可以对部分正确项给分。

- `results.overall` 保留全部请求。`results.non_truncated.overall` 仅纳入成功且 `finish_reason` 不为 `length` 的题。未截断但格式无效的题仍在分母中。报告应同时列出保留数、覆盖率和全量参考。
- 整题准确率为全部角色均正确的题数除以该范围题数。逐人准确率为正确角色数除以该范围角色总数，人数多的题权重更大。
- 若原题准确率为 $A_0$，六类扰动准确率为 $A_1,\dots,A_6$，则鲁棒性比值为 $R=(\sum_{i=1}^{6} A_i)/(6A_0)$。缺少任何组或 $A_0=0$ 时留空。`average_accuracy_change_pp` 表示相对原题的平均准确率变化，单位为百分点，负值表示下降。
- 条件鲁棒性按 `人数 + 题号` 配对。在同一评分范围内，分母只算原题已答对且有对应扰动记录的题，分子统计这些配对中扰动后仍答对的题。未截断分组要求两侧均符合纳入条件。

## 历史实验

以下数值来自 `assets/reports/` 内归档的实测记录。本轮用逐条数据离线复算，未重新启动大模型。若单独配置了 `MODEL_ASSETS_DIR`，请确认该目录下也有相同的 `reports/` 子目录。

### 2026 年 12 月 11 日的推理服务

记录位于 `assets/reports/qwen/20261211T100909Z-dCW4AP/`。`vllm-launch.txt` 记录 Qwen3.5-27B-FP8、双 RTX 3090 24 GiB、张量并行度 2、`max_model_len=65664`、`max_num_seqs=8`、显存目标 0.90，以及 eager 执行。报告记录 vLLM 0.28.0。`vllm-full.json` 中 168/168 请求成功。

![实际输入从 91 增至 32771 token 时，首 token 中位数从 0.167 秒增至 37.119 秒](images/qwen/ttft.png)

每档输出 8 token，输入 1031 时 TTFT P50 为 1.164 秒，输入 8191 时为 8.938 秒，输入 32771 时为 37.119 秒。图的横轴按测试档位等距排列。单独的长上下文测试每档 3 次、每次输出 128 token，实际输入 65531 时 TTFT P50 为 77.69 秒，E2E P50 为 90.60 秒，KV 缓存峰值达 100%。多轮测试第 10 轮累计输入 2527 token，前缀命中率 62.0%，TTFT 约 1.10 秒。

| 并发 | 输出 token/s | TTFT P50 秒 | TTFT P95 秒 | E2E P50 秒 | E2E P95 秒 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 9.47 | 1.17 | 1.18 | 27.02 | 27.70 |
| 2 | 17.53 | 1.82 | 2.30 | 29.22 | 29.36 |
| 4 | 32.66 | 4.19 | 4.24 | 31.27 | 31.66 |
| 8 | 50.12 | 4.49 | 8.72 | 35.18 | 38.83 |

![每档并发 20 个请求，单请求输入 1031、输出 256 token，吞吐随并发上升](images/qwen/throughput.png)

![从并发 4 到 8，TTFT P95 增加 4.48 秒](images/qwen/concurrency-latency.png)

并发从 4 提高到 8，总输出吞吐上升约 53%，首 token 的 P95 却增长约 105%。如果首屏等待预算小于 5 秒，当前样本支持优先复测并发 4。需要更大样本和真实请求长度分布才能制定容量目标。

![两张 GPU 分别采样 10374 次，峰值显存为 21189 和 22118 MiB](images/qwen/gpu.png)

GPU 4 和 5 平均利用率为 72.1% 和 85.0%。64K 单请求已占满 KV 缓存，因此不能把约 1K 输入时的并发 8 外推到 64K。

### 同版模型的 K&K 质量

![700 题中 632 题截断，剩余 68 题中有 56 题正确](images/qwen/kk-outcomes.png)

| 范围 | 整题 | 逐人 |
| --- | ---: | ---: |
| 所有请求 | 56/700，8.00% | 148/3465，4.27% |
| 未截断的成功请求 | 56/68，82.35% | 148/184，80.43% |

同批 `kk.json` 的 700 次 HTTP 请求均成功，但 632 题用尽长度预算，其中 630 题无正文、2 题只输出了部分正文。评分覆盖率为 **9.71%**。保留的 68 题中有 57 题是 2 至 3 人题，6 至 8 人题全部截断。另有 12 题因 Markdown 围栏违反格式要求。Random Pair 和 Flip Role 均无可评分样本，无法计算完整的六类扰动鲁棒性。82.35% 不能代表全部题目。

700 次请求的 TTFT 中位数为 493.89 毫秒，TPOT 中位数为 107.27 毫秒/token，E2E 中位数为 219.99 秒。只有 70 次出现正文，TTFC 中位数为 158.23 秒。应同时报告未展示正文的比例，才能解释推理片段很早到达但用户仍长时间等待的现象。

以下命令用归档 JSON 中的逐题记录离线重算分组分母，并复核各档的时延和吞吐。只需标准库及归档报告，无需数据集、服务或 GPU。

```bash
python - <<'PY'
import json
from evaluation.benchmark_vllm import summarize_case
from evaluation.kk_scoring import calculate_results
from project_paths import ASSETS_DIR

root = ASSETS_DIR / 'reports/qwen/20261211T100909Z-dCW4AP'
raw = json.loads((root / 'kk.json').read_text(encoding='utf-8'))
scores = calculate_results(raw['requests'])
for group in (scores['overall'], scores['non_truncated']['overall']):
    print(group['puzzle_correct_count'], group['request_count'], group['puzzle_accuracy'])
matrix = json.loads((root / 'vllm-full.json').read_text(encoding='utf-8'))
for suite in ('ttft', 'generation', 'concurrency', 'max_context'):
    for case in matrix['suites'][suite]:
        measured = summarize_case(case['target_prompt_tokens'], case['calibrated_prompt_tokens'],
                                  case['concurrency'], case['wall_seconds'], case['requests'])
        for field in ('ttft_seconds', 'ttfc_seconds', 'tpot_seconds', 'latency_seconds',
                      'output_tokens_per_second'):
            assert measured[field] == case[field], (case['case_id'], field)
        print(case['case_id'], measured['success_count'])
PY
```

### 2026 年 4 月 29 日的字段提取实验

`assets/reports/context/vllm_context_ttft_report_20260429_055111.json` 记录 `local-llm` 的五档合成输入，每档 3 次，输出上限 512。提示长度从 1858 增至 9059 个字符，15/15 次成功且包含目标值，首正文 P50 在 65 到 87 毫秒之间。当时的 `ttft` 只测首正文，对应当前的 `ttfc_seconds`。输出预览含额外解释，子串命中无法证明严格遵守输出格式。服务名、模板和缓存条件与 12 月实验不同，不能把两批数据连成趋势线。

同日 `assets/reports/chat/` 的两份并发 4 记录可用于检查分母。文件名结尾 `012731.json` 的 100 次请求全部失败，TTFT 统计为零，无法用于延迟比较。`013457.json` 中 100 次全部完成，耗时 147.43 秒，生成 25,600 token，输出吞吐 173.64 token/s，TTFT 中位数 1,917.72 毫秒。两条记录均为直接请求生成服务的历史压测，不含检索和写库。

## 接入应用

通过 [RAG 压测](../evaluation/benchmark_rag.py)连接隔离的测试环境。网关地址按 `--gateway-base-url`、`GATEWAY_BASE_URL`、本地 8080 依次选择。内部 API 地址按 `--python-base-url`、`PYTHON_BASE_URL`、本地 8000 依次选择。仅在已经有测试用户和已索引文档时使用下例，并替换对应 ID。脚本创建新的会话和消息。`--doc-id` 与 `--file` 必须且只能指定一项。选择 `--file` 会上传指定的文件，等待解析并跟踪 `meta.embedding_task_id` 对应的向量化任务，直到索引完成后才开始问答。

```bash
python -m evaluation.benchmark_rag --user-id 1 --doc-id 1 \
  --async-requests 1 --stream-requests 1 --concurrency 1
```

- 网关鉴权读取 `GATEWAY_API_KEY` 或 `GATEWAY_API_KEYS` 的首项，头名称由 `GATEWAY_API_KEY_HEADER` 决定。仅向 `GATEWAY_BASE_URL` 指定的网关发送密钥，未设置时使用默认网关。内部 API 和临时切换到其他地址的请求均不携带该密钥。
- 普通响应按 `{code, message, data}` 解包。SSE 必须携带递增 `id` 和 `type`，收到 `error` 或断流未收到 `done` 都计失败。网关首个 `gateway_metrics` 可使用编号 0，它记录上游首字节时间。正文计时以首个非空 `delta` 为准。`experience.client_ttft_ms` 和 `client_e2e_latency_ms` 来自客户端，`ttft_ms` 与 `e2e_latency_ms` 来自服务端，分别统计有效样本。
- 检查 `counts.failed_requests`、`monitor_snapshot.sample_count` 和 `monitor_snapshot.error_count`。未观测到的峰值为 `null`，有效的零值会保留。需要评估真实模型时先关闭 mock 回退，并按[性能测试指南](performance_test_guide.md)控制并发、检索配置与计费单价。
- 正常完成返回 0。压测请求失败、固定输出未达标或切片实验的重排回退返回 1。参数、环境、准备与执行异常返回 2，中断返回 130。质量指标单独检查。K&K 的答错、格式错误和截断，长文本测试的未命中，都可能在请求成功的情况下出现。
