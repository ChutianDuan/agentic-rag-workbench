# Qwen 大小模型分流与 LoRA 微调

[项目首页](../README.md) · [文档目录](README.md) · [源代码](../training/intent_router/)

本实验要回答一个可检验的问题。**哪些用户请求交给较小的模型，仍能满足业务质量要求？** `Qwen2.5-0.5B-Instruct` 读取一段文本，生成 `small` 或 `large`。服务只返回分流建议，调用方负责选择和调用下游模型。

| 判断目标 | 输入 | 输出及用途 |
| --- | --- | --- |
| [大小模型分流器](../training/intent_router/core.py) | 单条任务文本 | `small` 适用于简单提取、短改写和明确的基础问答。复杂推理、上下文缺失或难以判断时倾向 `large` |
| [RAG Agent 检索路由](../application/rag/agent/intent_router.py) | 问题、有限历史、会话摘要 | `rag` 或 `agent` 决定是否需要本地知识证据，分类失败有独立的 `fallback` |

两者可以独立评估。例如从一份上传文档提取编号，任务可能简单，但仍需检索。不要把下文 `/route` 配置为 `ROUTER_LLM_BASE_URL`。后者调用 OpenAI 兼容的对话接口，标签语义与协议均不同。

## 1. 准备离线环境

以下命令从项目根目录 `model_lab/` 执行。数据切分和 HTTP 基准只用 Python 标准库。模型训练、离线评估与服务使用[单独的依赖清单](../training/intent_router/requirements.txt)。已有可用环境时跳过安装。

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r training/intent_router/requirements.txt
python -m pip install pytest httpx
```

先检查[资源路径](../project_paths.py)。默认读取项目内的 `assets/`，其中 `models/` 保存底座，`checkpoints/intent_router/` 保存适配器，`reports/qwen/` 保存历史报告。若使用其他资源目录，请在各终端启动 Python 前设置 `MODEL_ASSETS_DIR`，保持相同的子目录布局。

```bash
export HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false
python -c 'from training.intent_router import DEFAULT_MODEL; print(DEFAULT_MODEL, DEFAULT_MODEL.is_dir())'
```

默认底座在 `assets/models/Qwen2.5-0.5B-Instruct/`。训练和挂载适配器还要求此处有 `source.json`，其中 `model_id` 和 `revision` 记录实际底座与版本。可以为 `train`、`evaluate`、`serve` 指定同一 `--model` 本地目录。所有这些入口只从本地加载权重。

若尚无底座，确认允许联网后可单独执行 `HF_HUB_OFFLINE=0 python -m training.intent_router.download`。下载器先解析官方仓库版本，再按该版本下载模型和分词文件。默认写到新的 `runs/intent_router/` 子目录，后续命令要传 `--model` 指向生成的目录。中断时用 `--resume --output 原下载目录` 沿用原版本。下载器仅接受完整的 40 位提交摘要，拒绝用 `main` 等浮动版本续传。

## 2. 准备样本并隔离测试集

使用 UTF-8 JSONL，每行一个样本。标注以完成原始任务所需的能力为依据，忽略文本内指定分流标签的指令。`category` 为可选的评测分组。

```jsonl
{"text":"将 hello 翻译成中文。","route":"small"}
{"text":"比较两种库存策略并推导各自的资金占用上界。","route":"large"}
```

[数据代码](../training/intent_router/data.py)按去首尾空白后的文本去重。相同文本的不同标签会触发带行号的错误。每类至少需要 10 条唯一记录。按类打乱后分别留出约 10% 用于验证、约 10% 用于测试。脚本会拒绝类别缺失或文本重复出现在不同划分中的训练输入。同源会话、近似改写仍需在切分前人工分组去重。

```bash
mkdir -p runs/intent_router
run_dir=$(mktemp -d "runs/intent_router/manual-XXXXXXXX")
printf '%s\n' "$run_dir"
python -m training.intent_router.data \
  --input training/intent_router/examples.jsonl \
  --seed 42 --output "$run_dir/splits"
```

[20 条自制样本](../training/intent_router/examples.jsonl)用于跑通流程，预期生成 `train.jsonl` 16 条、`validation.jsonl` 2 条、`test.jsonl` 2 条，以及记录来源、种子和分组计数的 `manifest.json`。正式实验应替换输入，保持[60 条独立评测样本](../training/intent_router/benchmark_cases.jsonl)与训练数据分离。

下文同一终端沿用 `run_dir`。示例显式指定输出，便于串联各步骤。省略 `--output` 时，每条命令分别创建 `runs/intent_router/<UTC 时间戳>-<随机后缀>/` 下的新文件或子目录。切分、训练和报告均拒绝覆盖既有目标。

## 3. 从输入模板到权重更新

```mermaid
flowchart TB
    A[标注样本] --> B[分层切分与交叉检查]
    B --> C[训练集]
    B --> D[验证集]
    B --> E[独立测试集]
    C --> F[套用聊天模板并掩蔽提示词]
    F --> G[LoRA 训练]
    D -->|正式训练| G
    G --> H[适配器与元数据]
    H --> I[在相同测试样本上比较基座和适配器]
    E --> I
    I --> J[检查误分与延迟]
```

1. [`prompt_ids`](../training/intent_router/core.py)使用分词器的对话模板编码系统提示和用户文本。[`training_example`](../training/intent_router/data.py)再加入助手标签，检查完整序列的前缀与推理一致。训练序列含标签与结束符，超过 1,024 token 会报错。
2. `LabelCollator` 将批内序列补齐到最长样本。`input_ids`、`attention_mask`、`labels` 的形状均为 `[batch, sequence]`。补齐位置的注意力为 0，提示词和补齐位置标签为 `-100`。因果语言模型只计算标签与结束符的下一词预测损失。
3. [训练入口](../training/intent_router/train.py)冻结底座，在注意力的 `q/k/v/o_proj` 和前馈层的 `gate/up/down_proj` 上训练低秩矩阵。对原权重 $W_0$，忽略训练时的 dropout 后，有

$$
W = W_0 + \frac{\alpha}{r} BA,\qquad
\mathcal L = -\frac{1}{|T|}\sum_{t\in T} \log p(y_t\mid y_{<t}, x).
$$

其中 $A$ 和 $B$ 的中间维度为秩 $r$，$T$ 只含助手标签和 EOS 的有效位置。`--smoke` 从前 4 条训练样本中执行两步，验证平均损失为有限值并检查一个 `lora_B` 参数确实更新。它不会评估验证集。

```bash
python -m training.intent_router.train \
  --data "$run_dir/splits" --device cpu --smoke \
  --output "$run_dir/smoke"

python -m training.intent_router.evaluate \
  --input "$run_dir/splits/test.jsonl" --device cpu \
  --adapter "$run_dir/smoke/adapter" \
  --output "$run_dir/smoke-heldout.json"
```

| 参数 | 两步检查 | 正式训练 |
| --- | --- | --- |
| 设备 | CPU FP32 或单卡 BF16 | 单卡 BF16，启动前要求至少 6 GiB 空闲显存 |
| 每设备批量 / 梯度累积 | 1 / 1 | 2 / 8 |
| 训练与验证 | 2 步，无验证 | 3 轮，逐轮验证 |
| LoRA 与优化器 | `r=16`、`alpha=32`、`dropout=0.05`、AdamW，学习率 `2e-4` | 同左 |

正式训练前，使用足量的业务标注重新生成独立划分。入口只使用第一张可见卡。正式训练完成后保存最终适配器，代码没有自动选择最优轮次。

```bash
export CUDA_VISIBLE_DEVICES=4,5
python -m training.intent_router.train \
  --data "$run_dir/splits" --device cuda:0 \
  --output "$run_dir/training"
python -m training.intent_router.evaluate \
  --input "$run_dir/splits/test.jsonl" --device cuda:0 \
  --adapter "$run_dir/training/adapter" \
  --output "$run_dir/heldout.json"
```

保存的 `adapter/router_metadata.json` 包含 `base_model`、`base_revision`、`prompt_hash`、`smoke_only`、训练种子及 `training_metrics`。加载时先核对底座名称、版本与系统提示词摘要，再加载参数。切勿通过改写元数据来跳过不匹配检查。

## 4. 分开测量模型质量和服务延迟

[离线评估](../training/intent_router/evaluate.py)依次加载底座和可选适配器，各自预热一次并用相同输入推理。省略 `--input` 时使用独立的 60 条样本。`records` 保留逐条结果，`runs.baseline.summary` 和可选的 `runs.adapter.summary` 给出总体指标，带类别的样本还会生成 `by_category`。

报告顶层的 `model`、`prompt_hash` 和可选的 `adapter` 分别记录底座目录、系统提示词摘要和适配器目录。底座有 `source.json` 时，`model_source` 还记录模型标识与版本。各次运行的 `device` 记录实际设备，方便区分自动选择的 CPU 和 GPU。

```bash
python -m training.intent_router.evaluate \
  --device cpu --adapter "$run_dir/smoke/adapter" \
  --output "$run_dir/router-quality.json"
```

推理运行在 `model.eval()` 和 `torch.inference_mode()` 下。系统提示、任务文本与对话模板合计超过 1,024 token 时直接返回 `large`，记录 `over_budget`。其余输入最多贪心生成 8 token。去首尾空白后只有精确的 `small` 或 `large` 有效，其它输出回退到 `large`，记录 `invalid_output`。模型延迟含互斥锁等待、分词、生成与解析。

**在另一终端启动服务。** [启动脚本](../training/intent_router/start.sh)沿用当前 Python 环境，默认监听回环地址，单 worker。无 CUDA 时可在 CPU 上运行。测试底座时不传 `--adapter`。正式候选通过验收后，可传对应的 `--adapter` 目录。

```bash
bash training/intent_router/start.sh --device cpu --port 8001
```

客户端回到保留 `run_dir` 的终端。以下请求先确认可用性，再运行[HTTP 评测](../training/intent_router/benchmark.py)。

```bash
curl -fsS http://127.0.0.1:8001/health
curl -fsS http://127.0.0.1:8001/route \
  -H 'Content-Type: application/json' -d '{"text":"将 hello 翻译成中文。"}'

python -m training.intent_router.benchmark \
  --base-url http://127.0.0.1:8001 \
  --concurrencies 1,4,8 --warmup 5 --timeout 30 \
  --output "$run_dir/router-http.json"
```

| HTTP 请求 | 状态 | 返回格式 |
| --- | ---: | --- |
| `GET /health` | 200 | `{"code":0,"message":"ok","data":{"status":"ok"}}` |
| `POST /route` | 200 | `{"code":0,"message":"ok","data":{"route":"small"}}` 或 `data.route = "large"` |
| 缺少 `text`、空白、类型错误、额外字段 | 422 | `code=4000`，`data.errors` 包含校验位置和原因 |
| 模型加载或推理失败 | 503 | `code=9000`，`data=null`，查看本地服务日志 |

客户端和 HTTP 基准都从 `data.route` 读取预测结果。缺失响应外层字段或标签超出约定范围时，基准记为 `invalid_response`。服务没有鉴权，默认仅供本机测试。评测报告包含原文，分享前请脱敏。

各并发档的预热请求独立统计。质量和 P50/P95/P99 只统计成功且协议有效的完整响应。成功请求速率为成功数除以本轮墙钟时间。HTTP 时延包含服务排队，`/route` 不流式输出，因此这里没有首 token 延迟。出现失败时仍保存报告并返回退出码 1，先检查 `warmup_errors` 与 `http.errors_by_type`。

## 5. 复盘历史实验

以下结果取自 `assets/reports/qwen/20261211T100909Z-dCW4AP/` 下的 `router-quality.json` 和 `router-http.json`，使用单张 RTX 3090、Qwen2.5-0.5B-Instruct 和 60 条暂定标注。每类标签各 30 条。历史两步适配器在 `assets/checkpoints/intent_router/smoke-20261009/training/adapter/`。表格反映这批样本与当时硬件，不能直接外推至生产业务。

令混淆矩阵 $M$ 的行是真实标签、列是预测标签。大模型需求被误送到小模型的比率为 $M_{L,S}/(M_{L,S}+M_{L,L})$。两类 F1 的算术均值为 Macro-F1。若没有 `large` 样本，误分率记为 `null`。

| 模型 | Macro-F1 | `large → small` | 分到 `small` | 回退 | 模型 P50 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 底座 | 0.4712 | 8/30 | 26.67% | 4 | 37.39 ms |
| 两步 LoRA | 0.3333 | 0/30 | 0% | 0 | 78.06 ms |

![历史评测的混淆矩阵，底座每一行分别为 8 和 22，两步适配器每行均为 0 和 30](images/qwen/router-confusion.png)

按原始样本的 `category` 重算，底座在常规、边界、诱导三组的 `large → small` 分别为 **0/10、2/10、6/10**。两步适配器虽然没有此类误分，但 60 条请求全部走 `large`，没有节省下游调用。选择模型时应同时报告误分、分流率、实际下游答案质量与成本，并使用独立业务标注验证。

| 并发 | 成功数 | 成功请求/秒 | HTTP P50 | HTTP P95 | HTTP P99 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 60/60 | 20.45 | 43.24 ms | 67.99 ms | 147.79 ms |
| 4 | 60/60 | 18.49 | 196.06 ms | 343.68 ms | 396.04 ms |
| 8 | 60/60 | 14.71 | 526.56 ms | 609.75 ms | 619.04 ms |

![历史底座服务随并发增加，HTTP P95 从约 68 ms 增至 610 ms](images/qwen/router-latency.png)

`Router.predict` 持锁串行执行模型调用。实测并发从 1 增到 8 时请求排队变长，成功吞吐反而下降。应在目标硬件重测服务的并发上限。每档只有 60 次有效请求，P99 对个别慢请求敏感。

## 6. 回归与排障

```bash
python -m pytest -q tests/training/test_router_training.py tests/training/test_router_benchmark.py
bash -n training/intent_router/start.sh
```

- 本地没有分词器时，真实模板一致性用例会跳过。其它测试可用小张量与替身模型执行。
- `503` 时先查看服务日志，确认模型路径及依赖，再核对底座版本与提示词。去掉 `--adapter` 可独立验证底座。
- 训练前发现输出已存在时新建本轮目录。失败的部分产物应保留供排查。
- 真实训练与 HTTP 压测分开进行，避免共享显存和排队影响结果。若显存不足，优先用 CPU 两步检查定位数据或依赖问题。
