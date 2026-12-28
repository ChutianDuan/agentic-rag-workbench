# 模型部署与接入验收

[环境与数据库](environment.md) · [脚本速查](../scripts/README.md) · [模型评测](model_evaluation.md)

从 `model_lab/` 执行。先让生成服务独立完成一次响应，再启用检索和工作台。下列 `dotenv` 片段表示在 **`model_lab/.env` 中修改同名项**，同一键只保留一个值。`bash` 片段在对应终端执行。API、Worker 和 vLLM 启动时各自读取配置，改动后需重新启动受影响的进程。

## 选择生成服务

| 配置 | 远端 API | 本地 vLLM |
| --- | --- | --- |
| `LLM_PROVIDER` | `api` | `local` |
| 访问地址 | `LLM_BASE_URL`，包含服务商要求的 API 前缀 | `VLLM_BASE_URL`，示例为 `http://127.0.0.1:9000` |
| 请求中的模型名 | `LLM_MODEL` | `VLLM_SERVED_MODEL_NAME` |
| 鉴权 | `LLM_API_KEY` | `VLLM_API_KEY` |
| `bash scripts/start_vllm.sh` | 核对配置并按设置探测模型列表 | 加载 `VLLM_MODEL_PATH`，在当前终端运行 vLLM |
| 适合首轮验证 | 无需本地生成显卡，先确认数据能否发往该服务 | 用单卡 7B 验证问答和工具调用。双卡 27B 可复现长上下文实验 |

[主模型客户端](../application/rag/modules/llm/service.py)按 OpenAI 兼容协议调用 `/chat/completions`。网关的 `/v1` 是应用 API，FastAPI 的 `/internal` 是内部业务 API。两者都不能作为生成模型地址。嵌入、网关和独立路由凭据各有用途，避免交叉使用。

### 远端 API

使用服务商实际启用的模型 ID 和 API 根地址。示例中的域名与模型名需要替换，密钥从当前环境或本地配置注入，避免提交到版本库。调用云端生成可能发送查询、检索片段和对话历史。

```dotenv
LLM_PROVIDER=api
LLM_ENABLE=true
LLM_BASE_URL=https://provider.example/v1
LLM_MODEL=your-chat-model
LLM_API_KEY=
LLM_TIMEOUT_SECONDS=60
LLM_MAX_TOKENS=512
LLM_TOKEN_LIMIT_FIELD=max_tokens
CHAT_ENABLE_MOCK_FALLBACK=false
```

```bash
bash scripts/start_vllm.sh
```

模板默认 `LLM_PROVIDER=api`，没有预填服务商地址、模型名和密钥。配置探测要求显式提供地址和模型名。`LLM_API_CHECK=true` 默认检查 `/models`，服务商可能不开放这个接口。探测失败时脚本默认警告，设置 `LLM_API_CHECK_STRICT=true` 可令其返回非零状态，或设置 `LLM_API_CHECK=false` 只检查配置。按下文做一次真实生成。若请求返回 400，先核对模型标识和服务要求的输出预算字段，例如 `max_tokens` 或 `max_completion_tokens`。验证 Agent 时另需确认模型能处理 `tools`、`tool_choice` 与工具结果。

## 本地推理准备

### 独立环境

本机 7B 验证及历史 27B 报告使用 `vllm-qwen35`。环境元数据为 Python 3.12.3、vLLM 0.28.0+cu129、PyTorch 2.13.0+cu129、Transformers 5.16.1。已有可用环境时直接检查版本。新建环境时根据当前驱动和可用的 CUDA wheel 选择安装方案。

```bash
conda create -n vllm-qwen35 python=3.12 pip -y
conda activate vllm-qwen35
python -m pip install -r application/rag/requirements-vllm.txt
python -m pip check
```

[推理依赖文件](../application/rag/requirements-vllm.txt)只声明 `vllm`，解析到的版本可能与历史环境不同。如果需要对齐历史 CUDA 12.9 构建，在**空的推理环境**中用以下安装步骤替换上面的 `pip install -r`。软件源需提供对应 wheel。

```bash
python -m pip install uv
uv pip install "vllm==0.28.0+cu129" "torch==2.13.0+cu129" "transformers==5.16.1" \
  --torch-backend=cu129 --extra-index-url https://wheels.vllm.ai/0.28.0/cu129
uv pip check
```

每次新开服务终端都要激活推理环境。将当前 Conda 的动态库目录放在该终端的搜索路径前部。离线模式下先确认模型已完整就位。

```bash
conda activate vllm-qwen35
export LD_LIBRARY_PATH="$CONDA_PREFIX/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 TOKENIZERS_PARALLELISM=false
export VLLM_USE_FLASHINFER_SAMPLER=0
export CUDA_VISIBLE_DEVICES=4,5
nvidia-smi -i 4,5
python - <<'PY'
import sys
from importlib.metadata import version
print(sys.version)
for package in ("vllm", "torch", "transformers"):
    print(package, version(package))
PY
```

### 核对本地分片

以下两条命令按需选用。`scripts.qwen_weights` 只读分片索引和 Safetensors 头部，核对张量名称与文件长度。检查通过后仍需启动模型验证实际加载和推理。

```bash
python -m scripts.qwen_weights assets/models/qwen2_5_7b_instruct
python -m scripts.qwen_weights assets/models/Qwen3.5-27B-FP8
```

| 当前本地模型 | 预期分片 | 本次只读核验总字节数 |
| --- | ---: | ---: |
| `qwen2_5_7b_instruct` | 4 | 15,231,271,888 |
| `Qwen3.5-27B-FP8` | 11 | 30,866,882,312 |

表中只统计索引引用的模型分片。路径和版本变化后应按当前快照重新核验。若自定义 `MODEL_ASSETS_DIR`，显式指定新的模型目录，同时调整 `VLLM_MODEL_PATH` 和本地嵌入路径。

## 设备分配

`CUDA_VISIBLE_DEVICES=4,5` 时，逻辑 `cuda:0` 对应物理 GPU 4，`cuda:1` 对应 GPU 5。只暴露 `5` 时，物理 GPU 5 的逻辑编号变成 `cuda:0`。启动脚本在未指定设备时默认暴露 4、5，其他主机应先按实际授权设备修改。

| 场景 | vLLM | API 与 Worker |
| --- | --- | --- |
| 单卡 7B 与检索分开 | 物理 4，TP=1 | 暴露 `4,5`，嵌入和重排使用 `cuda:1` |
| 只给检索进程看一张卡 | 物理 4，TP=1 | 暴露 `5`，嵌入和重排使用 `cuda:0` |
| 双卡 27B | 物理 4、5，TP=2 | `PYTHON_DISABLE_CUDA=true`，两个设备字段均为 `cpu` |
| 远端 API | 无本地生成进程 | 可按可用显存选 CPU 或 GPU |

API 和 Worker 是独立进程，首次调用时可能各自加载一份模型。`API_*`、`WORKER_*` 的可见设备和禁用开关覆盖通用 `PYTHON_*`。显式的 `EMBEDDING_DEVICE`、`RERANK_DEVICE` 应在两个进程中都有效。`MONITOR_GPU_IDS=4,5` 控制监控显示范围，不能用来限制显存分配。

## 单卡 7B 上线步骤

`Qwen2.5-7B-Instruct` 使用本地 4 分片目录。以下配置沿用本机单卡验证的显存比例、上下文长度、并发上限和工具解析参数。已有进程级 CUDA 覆盖项时一起核对。

```dotenv
LLM_PROVIDER=local
LLM_ENABLE=true
CHAT_ENABLE_MOCK_FALLBACK=false
VLLM_ENV=vllm-qwen35
VLLM_MODEL_PATH=./assets/models/qwen2_5_7b_instruct
VLLM_SERVED_MODEL_NAME=Qwen2.5-7B-Instruct
VLLM_HOST=127.0.0.1
VLLM_PORT=9000
VLLM_BASE_URL=http://127.0.0.1:9000
VLLM_API_KEY=
VLLM_CUDA_VISIBLE_DEVICES=4
VLLM_TENSOR_PARALLEL_SIZE=1
VLLM_GPU_MEMORY_UTILIZATION=0.80
VLLM_MAX_MODEL_LEN=8192
VLLM_DTYPE=auto
PYTHON_DISABLE_CUDA=false
PYTHON_CUDA_VISIBLE_DEVICES=4,5
EMBEDDING_DEVICE=cuda:1
RERANK_DEVICE=cuda:1
```

在完成上节环境准备的终端中执行。仅在可信回环测试环境使用空密钥。启动脚本让 vLLM 直接读取环境中的 `VLLM_API_KEY`，拒绝在本地服务命令行中传 `--api-key`。应用从 `VLLM_BASE_URL` 派生 `/v1` 地址，未填写时按 `VLLM_PORT` 连接回环地址。改端口时同步修改模板中已填写的 `VLLM_BASE_URL`。

```bash
bash scripts/start_vllm.sh \
  --enforce-eager --max-num-seqs 2 \
  --enable-auto-tool-choice --tool-call-parser hermes
```

`--enforce-eager` 使用 eager 执行。`--max-num-seqs 2` 限制同时调度的序列数。后两项允许模型自动选择工具，并从生成文本解析 Hermes 格式的工具调用。`8192` 是单个请求的输入与输出总预算，历史、系统提示、检索上下文和工具定义都占用输入。看到 `Application startup complete` 后，保留该终端并在另一个终端执行[服务验收](#服务验收)。

## 双卡 27B 历史配置

历史实验使用两张 24 GiB RTX 3090，通过 Marlin W8A16 路径加载 Qwen3.5 FP8 权重。下例保留当时的长度、并发、推理解析和张量并行参数，将服务端口统一到本项目的 9000，与 7B 互斥。建议先确认 7B 已释放显存和端口，再替换 `.env` 中的对应项。

```dotenv
LLM_PROVIDER=local
LLM_ENABLE=true
CHAT_ENABLE_MOCK_FALLBACK=false
VLLM_ENV=vllm-qwen35
VLLM_MODEL_PATH=./assets/models/Qwen3.5-27B-FP8
VLLM_SERVED_MODEL_NAME=Qwen3.5-27B-FP8
VLLM_HOST=127.0.0.1
VLLM_PORT=9000
VLLM_BASE_URL=http://127.0.0.1:9000
VLLM_API_KEY=
VLLM_CUDA_VISIBLE_DEVICES=4,5
VLLM_TENSOR_PARALLEL_SIZE=2
VLLM_GPU_MEMORY_UTILIZATION=0.90
VLLM_MAX_MODEL_LEN=65664
VLLM_DTYPE=auto
PYTHON_DISABLE_CUDA=true
EMBEDDING_DEVICE=cpu
RERANK_DEVICE=cpu
```

```bash
bash scripts/start_vllm.sh \
  --max-num-seqs 8 --reasoning-parser qwen3 \
  --disable-custom-all-reduce --enforce-eager
```

原实验的 65,664 token 预算由 65,536 输入和 128 输出组成。只核对单请求可在上述命令前临时设置 `VLLM_MAX_MODEL_LEN=4096`，并将 `--max-num-seqs` 改为 1。当前脚本还会指定服务模型名和 `--generation-config vllm`。`--reasoning-parser qwen3` 处理推理内容，Agent 自动工具调用仍需另外验证模型模板与解析器。

| 2026-12-11 归档实验 | 观测 | 部署含义 |
| --- | --- | --- |
| 约 1K 输入、256 输出、并发 8 | 总输出 50.12 token/s，首 token P95 为 8.72 秒 | 按用户等待时间和总吞吐共同选并发 |
| 65,531 输入、128 输出、3 个请求 | 首 token P50 为 77.69 秒，KV 缓存峰值 100% | 长请求应单测，检查客户端与网关超时 |
| 双卡峰值 | GPU 4 为 21,189 MiB，GPU 5 为 22,118 MiB | 单卡余量有限，检索或路由进程会继续占用显存 |

以上为 `assets/reports/qwen/20261211T100909Z-dCW4AP/` 中的历史记录，当前操作只核验了权重分片。对照方法和实验限制见[模型评测](model_evaluation.md)。开启 thinking 后首个事件可能只有推理片段，衡量首屏体验还要看首个正文时间。

## 服务验收

### 先测直接生成

在新终端回到 `model_lab/`，启用可运行 Python 3.10 以上的环境。下例用 `.env` 选定的主模型发出一条小请求。远端 API 可能计费。只为本地 vLLM 调用额外的 `/health` 和 `/v1/models`，并检查服务声明的模型 ID。

```bash
(
  set -e
  source scripts/env.sh
  load_dotenv "$PWD/.env"
  python - <<'PY'
import json
import os
import urllib.request

provider = os.environ["LLM_PROVIDER"]
if provider not in {"api", "local"}:
    raise ValueError("LLM_PROVIDER must be api or local")
local = provider == "local"
if local:
    root = os.getenv("VLLM_BASE_URL") or f"http://127.0.0.1:{os.getenv('VLLM_PORT') or '9000'}"
    root = root.rstrip("/").removesuffix("/v1")
    base = root + "/v1"
    model = os.environ["VLLM_SERVED_MODEL_NAME"]
    key = os.getenv("VLLM_API_KEY")
else:
    base = os.environ["LLM_BASE_URL"].rstrip("/")
    model = os.environ["LLM_MODEL"]
    key = os.getenv("LLM_API_KEY")
def request(url, body=None):
    req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    if key:
        req.add_unredirected_header("Authorization", "Bearer " + key)
    return req

opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if local else urllib.request.build_opener()
if local:
    with opener.open(root + "/health", timeout=10) as resp:
        print("health", resp.status)
    req = request(base + "/models")
    with opener.open(req, timeout=10) as resp:
        assert model in {entry["id"] for entry in json.load(resp)["data"]}
payload = {
    "model": model, "messages": [{"role": "user", "content": "请只回复部署成功"}],
    os.getenv("LLM_TOKEN_LIMIT_FIELD", "max_tokens"): 64,
    "temperature": 0, "stream": False,
}
if local:
    payload["chat_template_kwargs"] = {"enable_thinking": False}
req = request(base + "/chat/completions", json.dumps(payload).encode())
with opener.open(req, timeout=120) as resp:
    choice = json.load(resp)["choices"][0]
text = choice["message"].get("content") or ""
assert text.strip(), choice.get("finish_reason")
print(model, choice.get("finish_reason"), text[:100])
PY
)
```

### 再测流式响应

下例直接连接本地 vLLM，分别请求非流式和流式各一次，报告写入新的 `runs/evaluation/` 子目录。`benchmark_chat` 按进程环境选择地址，因此显式传入本地服务的 URL 和模型名。

```bash
(
  source scripts/env.sh
  load_dotenv "$PWD/.env"
  test "$LLM_PROVIDER" = local || exit 1
  python -m evaluation.benchmark_chat \
    --base-url "$VLLM_BASE_URL" --model "$VLLM_SERVED_MODEL_NAME" \
    --mode both --requests 1 --concurrency 1 --max-tokens 64
)
```

vLLM 使用 OpenAI 流格式，正常以 `[DONE]` 收尾。工作台连接的是网关的 `/v1/chat/stream` 或 `/v1/agent/chat/stream`，这里每条事件带递增 `id` 和 `data.type`，最终为 `done` 或 `error`。验收时核对两类接口各自的结束信号。若 27B 开启思考且正文为空，先看 `finish_reason` 和生成预算。

## 切换检索模型

生成模型与向量模型可以独立部署。先选嵌入提供商，再确定是否启用重排。API 与 Worker 要使用完全相同的模型、前缀、归一化设置和索引表。

| `EMBEDDING_PROVIDER` | 模型与连接方式 |
| --- | --- |
| `sentence_transformers` | 读取 `EMBEDDING_MODEL` 对应的 Sentence Transformers 目录或模型名。模板使用 Qwen3-Embedding-0.6B |
| `openai_compatible` | 调用 `EMBEDDING_BASE_URL` 后的 `/embeddings`，使用独立的 `EMBEDDING_API_KEY` 和模型 ID。这会将待编码文本发给该服务 |
| `kalm_local` | 仅加载可信本地 KaLM 基座或 PEFT 适配器。复用[训练加载器](../training/retrieval/model.py)，支持直接加载 LoRA |

### 使用本地 KaLM

在 API 和 Worker 共用的环境中补齐检索依赖。以下第二阶段适配器路径对应当前归档，若使用自己训练的模型，替换为对应的 `final/`。只用基座时将 `EMBEDDING_MODEL` 设为 `./assets/models/kalm_embedding`。

```bash
conda activate rag-api
python -m pip install -r application/rag/requirements.txt -r training/retrieval/requirements.txt
python -m pip check
test -f assets/models/kalm_embedding/config.json
test -f assets/checkpoints/retrieval/kalm_05b_lora_triplet_stage2/final/adapter_config.json
```

```dotenv
EMBEDDING_PROVIDER=kalm_local
EMBEDDING_MODEL=./assets/checkpoints/retrieval/kalm_05b_lora_triplet_stage2/final
EMBEDDING_QUERY_PREFIX="Instruct: Given a query, retrieve documents that answer the query\nQuery: "
EMBEDDING_DOCUMENT_PREFIX=
EMBEDDING_NORMALIZE=true
RETRIEVAL_RECALL_PROVIDER=lancedb
VECTOR_STORE_PROVIDER=lancedb
LANCEDB_TABLE=chunk_vectors_kalm_stage2
RERANK_ENABLE=false
HF_HUB_OFFLINE=1
```

模型目录中的自定义代码会在本机执行。适配器引用以 `/models/kalm_embedding` 结尾的绝对基座路径时，加载器使用当前资源根中的 `models/kalm_embedding`。查询前缀需替换模板的默认值，保留 `\n` 和尾部空格。当前长度上限 256 token。先按[检索训练手册](retrieval_training.md)中的编码测试核对向量形状，再接入应用。

### 重新建索引并验证

更换向量模型、适配器或前缀后，使用全新的 `LANCEDB_TABLE`。即使向量维度相同，旧向量也可能无法与新查询比较。同步重启 API 和 Worker。已有文档可利用已解析的片段重新编码，首次入库的新文档直接走上传流程。

下例会写入任务、索引和 MySQL 元数据。仅在授权的目标库中操作，迁移前同时备份数据库、索引和配置。默认连接本机 8000 与 8080，非默认端口需先设置 `PYTHON_BASE_URL`、`GATEWAY_BASE_URL`。

```bash
(
  set -euo pipefail
  source scripts/env.sh
  load_dotenv "$PWD/.env"
  api="${PYTHON_BASE_URL:-http://127.0.0.1:8000}"
  gateway="${GATEWAY_BASE_URL:-http://127.0.0.1:8080}"
  read -r -p '待重建的 doc_id ' doc_id
  [[ "$doc_id" =~ ^[1-9][0-9]*$ ]] || exit 1
  task_id=$(curl -fsS -X POST "$api/internal/lancedb/documents/$doc_id/rebuild" |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["task_id"])')
  mapfile -t auth < <(build_gateway_auth_headers)
  poll_gateway_task "$gateway" "$task_id" rebuild 90 "${auth[@]}"
  curl -fsS "$api/internal/lancedb/status?doc_id=$doc_id"
  curl -fsS "$api/internal/search" -H 'Content-Type: application/json' \
    -d "{\"doc_id\":$doc_id,\"query\":\"文档的核心内容是什么？\",\"top_k\":3}"
)
```

逐个确认目标文档 `index_status=indexed`，检查 `data.hits` 中的文档、片段和原文是否一致。KaLM 的 `document_indexes.embedding_model` 以 `kalm_local:` 开头，和模型路径、文件元数据、前缀等配置相关。409 通常需要核对向量空间与建索引状态。回滚时应同步恢复原模型、索引表和匹配的元数据。

重排独立于向量编码。准备可信、完整的本地模型或缓存后，再设置 `RERANK_ENABLE=true`、`RERANK_PROVIDER=cross_encoder` 和 `RERANK_MODEL`。离线可用 `RERANK_LOCAL_FILES_ONLY=true`、`RERANK_DOWNLOAD_IF_MISSING=false`。验证真实重排时将 `RERANK_FALLBACK_TO_RECALL=false`，检查搜索结果的 `data.metrics.rerank`。允许回退时，重排不可用会保留召回顺序。

## 区分两种路由

| 比较项 | 独立模型分流实验 | 应用内 Agent 检索路由 |
| --- | --- | --- |
| 要解决的问题 | 下游应选小模型还是大模型 | 是否需要本地资料证据 |
| 入口 | `POST /route`，正文为 `{"text":"…"}` | `POST /v1/agent/chat` 或 `POST /v1/agent/chat/stream` |
| 输出 | `data.route` 为 `small` 或 `large`，调用方决定下一步 | 规则与轻量模型判定 `rag` 或 `agent`，失败时记录 `fallback` 并交回 Agent |
| 加载方式 | [Qwen2.5-0.5B 与可选 LoRA](intent_training.md) | [检索路由器](../application/rag/agent/intent_router.py)调用 OpenAI 兼容的轻量对话模型 |

独立服务单 worker，默认 8001。已安装 `training/intent_router/requirements.txt` 后，可以用 CPU 与主模型并行验证。另开终端执行两条 `curl`。

```bash
CUDA_VISIBLE_DEVICES="" bash training/intent_router/start.sh --device cpu --port 8001
```

```bash
curl -fsS http://127.0.0.1:8001/health
curl -fsS http://127.0.0.1:8001/route -H 'Content-Type: application/json' \
  -d '{"text":"把 hello 翻译为中文。"}'
```

应用内分类器通过 `ROUTER_LLM_MODEL` 显式选择模型，留空时歧义问题会交回 Agent。连接同一目标时可继承主模型地址和密钥，独立服务使用 `ROUTER_LLM_BASE_URL`、`ROUTER_LLM_API_KEY`。它需要接受 `/chat/completions` 请求并返回可解析的分类正文，不能将 `/route` 填到这里。

### 核对 Agent 工具调用

在工作台选择已有资料的用户和会话，提问“列出当前知识库的文档”。检查 Agent 的运行记录和 `GET /v1/agent/runs/{id}/steps` 中的 `tool_calls`，确认工具名、输入、返回状态与列表匹配。再问“根据知识库中的资料，概括这份文档的主题”，核对实际引用。只有回答文本时，仍需确认工具调用和检索证据是否符合预期。

## 常见故障

| 症状 | 处理顺序 |
| --- | --- |
| 401、404 或模型 ID 不存在 | 根据 `LLM_PROVIDER` 核对地址与密钥，检查实际 `/v1/models` 列表，排除重复的 `/v1` 前缀 |
| 缺动态库、Marlin 加载失败 | 比对环境内 vLLM、PyTorch、Transformers 版本与 CUDA wheel，确认当前环境的 `lib` 路径和 GPU 能力 |
| 启动时显存不足 | 用 `nvidia-smi -i 4,5` 核对占用，让检索或路由先用 CPU，再减少并发和上下文预算 |
| 首 token 很慢或排队 | 对照真实输入长度、KV 缓存占用与并发，分别看首 token 和首正文。单请求超预算需要减少上下文或输出 |
| 模型能聊天但工具调用失败 | 核对 7B 启动时的 `--enable-auto-tool-choice` 和 `--tool-call-parser hermes`，检查服务端错误与步骤记录 |
| 意图服务 503 | 检查本地底座、适配器元数据、`base_revision` 与 `prompt_hash`。先去掉适配器验证底座，再检查 GPU 余量 |
