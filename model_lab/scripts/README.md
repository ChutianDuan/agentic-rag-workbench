# 服务脚本与验收命令

[运行环境](../docs/environment.md) · [模型部署](../docs/model_deployment.md) · [评测入口](../docs/model_evaluation.md)

所有命令从 `model_lab/` 执行。首次运行先准备 MySQL、Redis、Python 环境、前端依赖和支持 MySQL、Redis 的 Drogon。启动脚本读取 `model_lab/.env`，命令行导出的变量优先于文件值。配置示例见 [`.env.example`](../.env.example)。

## 日常操作

初始化和启动分开操作。`init_db.sh` 会写数据库，已完成迁移的环境可以直接执行第二行。远端模型先验证接口，本地 vLLM 需在另一终端单独启动。

```bash
bash scripts/init_db.sh
START_FRONTEND=true bash scripts/start_all.sh start
bash scripts/start_all.sh status
bash scripts/start_all.sh logs gateway
```

[进程管理脚本](start_all.sh)接受以下参数。省略动作时执行 `start`，省略目标时使用 `all`。

```text
bash scripts/start_all.sh [start|stop|restart|status|logs] [all|api|worker|gateway|frontend]
bash scripts/start_all.sh e2e [test-file]
bash scripts/start_all.sh help
```

| 目的 | 命令 |
| --- | --- |
| 启动 API、Worker、Gateway | `bash scripts/start_all.sh start` |
| 只启动 API 和 Worker | `START_GATEWAY=false START_FRONTEND=false bash scripts/start_all.sh start` |
| 单独启动开发前端并指定端口 | `FRONTEND_PORT=5199 bash scripts/start_all.sh start frontend` |
| 单独重启 Worker | `bash scripts/start_all.sh restart worker` |
| 检查 API 状态 | `bash scripts/start_all.sh status api` |
| 继续跟踪最近 120 行网关日志 | `LOG_LINES=120 FOLLOW_LOGS=true bash scripts/start_all.sh logs gateway` |
| 停止开发前端 | `bash scripts/start_all.sh stop frontend` |
| 停止由此脚本管理的应用进程 | `bash scripts/start_all.sh stop` |

`start all` 依次启动 API、Worker、可选网关、可选前端。`stop all` 按相反顺序处理已有 PID，包含单独启动过的前端。`restart all` 再次依据当前启动开关选择服务，若需要工作台，应继续传 `START_FRONTEND=true`。单服务操作直接作用于指定目标。启动出错时，先执行 `status` 检查先前已启动的服务。

- 管理器使用 Linux `/proc`、`setsid` 和 `flock`。启动、停止和重启操作互斥。再次 `start` 会跳过已确认运行的服务，检查其就绪情况请执行 `status`。标准输出与错误写入 `logs/<service>.log`，重新启动前请另存需保留的日志。
- 每个服务独占一个进程组。`.run/<service>.pid` 记录 PID、服务名、系统启动标识、进程启动时刻和项目路径。操作前还会核对进程所有者、进程组与会话首领。`status` 对可确认的 HTTP 服务显示探测结果，Worker 仅检查进程，消费能力另用测试任务验证。
- 停止时先向已核验的进程组发送 TERM，等待 `STOP_WAIT_SECONDS` 后仅在身份仍匹配时发送 KILL。应提前让写入和运行中的任务完成。手动以前台脚本启动的进程独立管理。
- vLLM、独立分类器、MySQL 和 Redis 均不在 `all` 范围内。

出现 `unverified` 表示记录不完整、所属关系无法核验或 PID 已由其他进程使用。管理器会保留记录并拒绝对该服务启动、停止和重启。仅含 PID 的旧记录在该 PID 仍存活时也会触发此提示。可用下面的只读命令核对，结合监听端口和日志确认原服务是否仍在运行。请通过原启动方式管理仍在运行的旧服务，确认记录失效后再单独移走该记录。

```bash
service=api
read -r pid _ < ".run/${service}.pid"
if [[ "$pid" =~ ^[1-9][0-9]*$ ]]; then
  ps -p "$pid" -o user,pid,pgid,sid,lstart,comm
fi
```

## 入口与配置

| 入口 | 实际执行内容 |
| --- | --- |
| [`bash scripts/init_db.sh`](init_db.sh) | 建库、按配置授权，应用 `application/db/init.sql` 与 001–007 等迁移，最后列出表 |
| [`bash scripts/start_api.sh`](start_api.sh) | Uvicorn 启动 `application.rag.main:app`。`APP_RELOAD=true` 可在开发时自动重载，重载会丢失进程内续传状态 |
| [`bash scripts/start_worker.sh`](start_worker.sh) | 运行 `celery -A application.rag.tasks.celery_app worker`，默认 `threads` 池并发 4 |
| [`bash application/gateway/scripts/start_gateway.sh`](../application/gateway/scripts/start_gateway.sh) | 直接执行 `GATEWAY_BUILD_DIR/cpp_gateway`，要求二进制已存在 |
| [`bash scripts/start_vllm.sh`](start_vllm.sh) | `LLM_PROVIDER=api` 时检查服务配置，`local` 时前台启动 vLLM。附加参数转交本地 `vllm serve`。鉴权使用环境变量 `VLLM_API_KEY` |
| [`python -m scripts.qwen_weights`](qwen_weights.py) | 只读核对分片索引、Safetensors 头部与长度。默认检查资源根的 `models/Qwen3.5-27B-FP8`，可显式传其他分片模型目录 |
| [`bash training/intent_router/start.sh`](../training/intent_router/start.sh) | 当前 Python 环境启动独立的 `small/large` 路由服务，默认端口 8001 |

权重工具只在显式传入 `--pull` 时执行 Git LFS 拉取，要求目标本身是干净的模型 Git 仓库。归档资源目录使用只读检查即可。训练、评测由各自的 Python 模块管理，命令见[意图微调](../docs/intent_training.md)、[检索训练](../docs/retrieval_training.md)与[模型评测](../docs/model_evaluation.md)。

### 常用变量

| 变量 | 模板值或脚本默认值 | 行为 |
| --- | --- | --- |
| `START_FRONTEND`、`START_GATEWAY` | `false`、`true` | 控制启动 `all` 所含服务 |
| `START_INIT_DB` | `false` | 启动 `all` 前运行初始化脚本，会写入目标库 |
| `START_WAIT_SECONDS`、`STOP_WAIT_SECONDS` | 20、8 | 前者为 HTTP 就绪检查次数，每次探测后约等 1 秒。后者为正常退出等待秒数 |
| `LOG_LINES`、`FOLLOW_LOGS` | 80、`false` | 日志尾部行数和是否继续跟踪 |
| `APP_PORT`、`GATEWAY_LISTEN_PORT`、`FRONTEND_PORT` | 8000、8080、5173 | Vite 使用 `--strictPort`，端口冲突时启动失败 |
| `PYTHON_BASE_URL`、`GATEWAY_BASE_URL`、`FRONTEND_BASE_URL` | 管理器和验收脚本按监听配置共同推断 | 显式地址优先。`PYTHON_BASE_URL` 还用于网关访问 FastAPI |
| `VITE_PROXY_TARGET` | 由管理器传入网关地址 | Vite 将 `/health` 与 `/v1` 转发至此 |
| `GATEWAY_BUILD_DIR`、`BUILD_JOBS` | `build/gateway`、4 | 相对路径从项目根解析。进程管理器仅在二进制缺失时调用 CMake |
| `RAG_API_ENV`、`RAG_API_VENV` | `rag-api`、`./.venv` | API 与 Worker 共享的 Conda 环境名和虚拟环境目录 |
| `VLLM_ENV`、`VLLM_VENV` | 按本机独立推理环境填写 | 7B 与 27B 示例显式指定 `vllm-qwen35` |

[`env.sh`](env.sh)由其他脚本通过 `source` 加载，处理环境优先级、解释器激活、CUDA 可见性、鉴权头和任务轮询。API 与 Worker 分别使用 `API_DISABLE_CUDA`、`WORKER_DISABLE_CUDA` 和 `API_CUDA_VISIBLE_DEVICES`、`WORKER_CUDA_VISIBLE_DEVICES` 覆盖通用的 `PYTHON_*`。本地生成用 `VLLM_CUDA_VISIBLE_DEVICES`。未设置进程设备且 `CUDA_VISIBLE_DEVICES` 未定义时，脚本默认暴露物理 GPU 4、5。

### 端口和二进制变化

`start_all.sh` 为 API 探测 `/openapi.json`，为网关探测 `/health`，为前端探测 `/`。它和两个 E2E 脚本共用 [`env.sh`](env.sh) 的地址解析逻辑。缺省时使用 `APP_HOST`、`GATEWAY_LISTEN_HOST`、`FRONTEND_HOST` 和各自端口，监听 `0.0.0.0` 时访问 `127.0.0.1`，监听 `::` 时访问 `[::1]`。只改本机端口时，在同一终端执行以下命令即可。

```bash
export APP_PORT=8100 GATEWAY_LISTEN_PORT=8180 FRONTEND_PORT=5199
START_FRONTEND=true bash scripts/start_all.sh start
bash scripts/start_all.sh status
```

如经反向代理访问，可显式设置上表中的访问地址。若已设置 `VITE_PROXY_TARGET`，浏览器开发代理继续使用该目标。单独执行网关启动脚本时，FastAPI 地址默认使用 `127.0.0.1` 与 `APP_PORT`，非回环部署请设置 `PYTHON_BASE_URL`。

修改 C++ 后需要主动重新构建。若已设置自定义构建目录，确保它与启动时的 `GATEWAY_BUILD_DIR` 一致。

```bash
build_dir="${GATEWAY_BUILD_DIR:-build/gateway}"
cmake --build "$build_dir" --parallel 4
(cd "$build_dir" && ctest --output-on-failure)
bash scripts/start_all.sh restart gateway
```

## 测试与真实链路

### 本地回归

```bash
bash scripts/ci_smoke.sh
```

[`ci_smoke.sh`](ci_smoke.sh)运行 Python 编译检查、`pytest tests` 和脚本语法检查。检测到 npm 时还会在前端目录依次执行 `npm run lint`、`npm test` 和 `npm run build`，构建输出进入临时目录。缺少 npm 时跳过该部分。C++ 测试按上一节单独运行。若缺少可选训练或评测依赖，核对 pytest 的跳过项目，避免把跳过当作验收通过。

### 写入式端到端检查

使用隔离测试库和可公开的短文档。命令会保存用户、文档或会话等业务数据，调用远端服务时可能计费。默认文件为项目根 `README.md`。若网关启用了鉴权，验收脚本使用 `GATEWAY_API_KEY`，缺省时使用 `GATEWAY_API_KEYS` 的首个配置项和 `GATEWAY_API_KEY_HEADER` 指定的请求头。

```bash
TOP_K=3 QUERY_TEXT='这份文档介绍了哪些功能？' bash scripts/start_all.sh e2e ./README.md
```

该命令调用 [`e2e_all.sh`](e2e_all.sh)，按顺序创建测试用户、上传文档、等待入库、创建会话、提交普通异步问答、检查助手消息、读取监控。`TOP_K` 为 1–10。脚本校验资料归属、索引就绪和唯一成功回答，要求所有引用来自刚上传的文档，并用第一条引用对应的片段测试内部搜索。缺少引用或未找回片段都会报错。这一步用于验证引用能回查，不能当作独立人工标注的检索质量评估。

仅验证上传与入库时，使用已有测试用户的实际 ID。脚本默认 ID 为 1，该用户必须存在。

```bash
read -r -p '已有测试用户的 user_id ' test_user
[[ "$test_user" =~ ^[1-9][0-9]*$ ]] && USER_ID="$test_user" bash scripts/e2e_ingest.sh ./README.md
```

[`e2e_ingest.sh`](e2e_ingest.sh)与完整流程都通过 `GET /v1/tasks/{task_id}` 轮询任务，解析完成后继续跟踪 `data.meta.embedding_task_id`。每次调用轮询函数最多检查 90 轮。超时后保留任务 ID，查 `logs/worker.log` 和任务最终状态，避免重复上传。聊天 SSE、Agent 工具调用和真实浏览器交互需按[首轮验收](../docs/environment.md#启动与首轮验收)另行验证。
