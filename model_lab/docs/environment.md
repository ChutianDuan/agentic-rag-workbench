# 从空环境启动 Model Lab

[文档导航](README.md) · [模型部署](model_deployment.md) · [脚本速查](../scripts/README.md)

所有命令都从 **`model_lab/`** 执行。在独立环境先跑通一个用户、一份短文档和一次问答，再接入业务数据。只做离线实验时，可直接按[检索训练](retrieval_training.md)、[意图微调](intent_training.md)或[模型评测](model_evaluation.md)准备依赖，无需启动整套应用。

## 进程与端口

```mermaid
flowchart TB
    Web[工作台 5173] -->|/v1 与 /health| Gateway[网关 8080]
    Gateway -->|/internal| API[FastAPI 8000]
    Gateway --> DB[(MySQL 3306)]
    Gateway --> Redis[(Redis 6379)]
    API --> DB
    API --> Redis
    Redis --> Worker[Celery Worker]
    Worker --> DB
    Worker --> Files[(上传文件与 LanceDB)]
    API --> Files
    API --> Model[远端 API 或本地 vLLM 9000]
    Worker --> Model
```

| 进程 | 作用 | 如何判断就绪 |
| --- | --- | --- |
| MySQL、Redis | 关系数据、任务队列、结果和网关限流 | 使用应用账号核对库表、Redis DB 和凭据 |
| FastAPI | 检索、普通流式问答、Agent、内部管理接口 | `GET /internal/health` 返回 HTTP 200 且 `data.ok=true` |
| Celery Worker | 文档解析、向量化、异步普通问答 | 进程存活后，用真实小任务检查消费和结果 |
| Drogon 网关 | 对外路由、鉴权、限流、上传和 SSE 代理 | `GET /health` 检查 `mysql`、`redis`、`python` 三项 |
| Vite 工作台 | 同源代理 `/v1`、`/health`，展示会话、文档和运行记录 | 浏览器打开 `http://127.0.0.1:5173/`，检查实际请求 |
| 生成模型 | 远端服务或单独运行的 vLLM | 直接请求模型并核对有效正文与流式结束信号 |
| 可选意图服务 | 独立的 `small/large` 分类实验，默认 `127.0.0.1:8001` | `GET /health` 和 `POST /route` |

应用端口与模型端口分开。MySQL、Redis、vLLM、独立意图服务各自管理。单机开发建议只监听回环地址，外部用户通过受控入口访问工作台和网关，避免直接暴露 `/internal`。

## 准备依赖

使用 Linux、Bash 4 以上、`curl`、MySQL 客户端、CMake 3.16 以上、C++17 编译器、Node.js 和 npm。进程管理器需要 `setsid`、`flock` 和可读的 Linux `/proc`。前端锁文件中的 ESLint 10 要求 Node.js `^20.19.0 || ^22.13.0 || >=24`，可用 22.13 以上的 22.x。下面先检查根目录和工具。

```bash
test -f project_paths.py && test -f .env.example && test -d application/rag
command -v bash setsid flock curl mysql cmake c++ python3 node npm
test -r /proc/self/stat && test -r /proc/sys/kernel/random/boot_id
python3 --version
cmake --version
node --version
npm --version
```

以下安装命令用于新环境，需要可用的软件源。已有环境可先做依赖检查。应用开发环境按 Python 3.10 配置，`requirements-dev.txt` 会引入运行依赖，包含支持 MySQL 8 认证的 `PyMySQL[rsa]`。只部署业务进程可改用 `application/rag/requirements.txt`。

```bash
conda create -n rag-api python=3.10 pip -y
conda activate rag-api
python -m pip install -r application/rag/requirements-dev.txt
python -m pip check
npm --prefix application/frontend ci
npm --prefix application/frontend run typecheck
```

使用项目虚拟环境时，改用 `python3.10 -m venv .venv` 和 `source .venv/bin/activate`，然后进行相同的依赖安装。启动脚本会尝试切换环境，最终以启动日志中的实际解释器环境为准。vLLM 使用独立环境，防止 CUDA、Torch 和 Transformers 版本相互影响。KaLM 本地推理的可选依赖见[模型部署](model_deployment.md)。

## 构建带数据库支持的网关

网关直接写入上传记录并使用 Redis 限流。[CMake 项目](../application/gateway/CMakeLists.txt)要求 libcurl 和启用 **MySQL、Redis** 的 Drogon。使用已配置好的 vcpkg 时，确认相同 triplet 中已安装 `drogon[mysql,redis]` 与 `curl`。如需从源码编译 Drogon，启用 `BUILD_ORM=ON`、`BUILD_MYSQL=ON`、`BUILD_REDIS=ON`，并提供 MySQL 或 MariaDB 客户端与 hiredis 的开发库。检查最终 CMake 探测结果，只有开关打开仍可能缺少驱动。

```bash
export VCPKG_ROOT="${VCPKG_ROOT:-$HOME/vcpkg}"
triplet="${VCPKG_TARGET_TRIPLET:-x64-linux}"
"$VCPKG_ROOT/vcpkg" list | grep -E 'drogon|hiredis|mariadb|mysql|curl'
cmake -S application/gateway -B build/gateway \
  -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=ON \
  -DCMAKE_TOOLCHAIN_FILE="$VCPKG_ROOT/scripts/buildsystems/vcpkg.cmake" \
  -DVCPKG_TARGET_TRIPLET="$triplet"
cmake --build build/gateway --parallel 4
(cd build/gateway && ctest --output-on-failure)
test -x build/gateway/cpp_gateway
```

若系统有多套 Drogon，先选定完整安装前缀。下例适合前缀内同时存在 `lib/cmake/Drogon` 和 `share/hiredis` 的安装。依实际包布局调整两个目录，确保工具链、triplet 与预编译库匹配。使用新的构建目录可避开旧缓存。

```bash
read -r -p '完整安装前缀的绝对路径 ' native
test -f "$native/lib/cmake/Drogon/DrogonConfig.cmake"
export GATEWAY_BUILD_DIR=build/gateway-native
cmake -S application/gateway -B "$GATEWAY_BUILD_DIR" \
  -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=ON \
  -DCMAKE_PREFIX_PATH="$native" -DDrogon_DIR="$native/lib/cmake/Drogon" \
  -Dhiredis_DIR="$native/share/hiredis"
cmake --build "$GATEWAY_BUILD_DIR" --parallel 4
(cd "$GATEWAY_BUILD_DIR" && ctest --output-on-failure)
```

后续启动使用同一个 `GATEWAY_BUILD_DIR`。自定义编译器、`VCPKG_OVERLAY_TRIPLETS` 和 `VCPKG_TARGET_TRIPLET` 应在首次配置时传给 CMake。静态 Drogon 缺少数据库依赖时会在配置阶段报错。共享库可能隐藏私有依赖，遇到警告要结合运行时健康检查确认。

## 配置分三层理解

用[模板](../.env.example)创建本项目自己的 `.env`。已存在时保留原文件。Bash 脚本会执行其中的赋值语句，只加载可信文件。使用 `KEY=value` 格式，含空格的内容加引号，不在值中拼接依赖 Shell 扩展的表达式。主机已导出的变量优先于文件，重新开终端验证时注意保留必要的覆盖项。

```bash
[ -e .env ] || (umask 077 && cp .env.example .env)
```

### 1. 基础设施与数据

先设置 `MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_DATABASE`、`MYSQL_USER`、`MYSQL_PASSWORD` 和 `REDIS_HOST`、`REDIS_PORT`、`REDIS_PASSWORD`、`REDIS_DB`。模板中 Redis 0 号库用于应用，1 和 2 号库分别用作 Celery broker 和结果后端。更换地址、端口或密码时同时修改 **`CELERY_BROKER_URL` 和 `CELERY_RESULT_BACKEND`**。URL 中密码的特殊字符需要百分号编码。

| 目录或参数 | 用途与部署要求 |
| --- | --- |
| `STORAGE_ROOT=./data`、`UPLOAD_DIR=./data/uploads` | 网关与 Worker 要能读写同一批文件。跨进程、跨容器保持相同的绝对挂载路径 |
| `LANCEDB_PATH=./data/lancedb`、`LANCEDB_TABLE=chunk_vectors` | 查询和入库必须指向同一张表。切换向量空间时使用新表 |
| `MODEL_ASSETS_DIR=./assets` | 存放 `models/`、`checkpoints/`、`datasets/`、`processed/`、`reports/`。直接运行训练和评测模块时显式导出自定义路径 |
| `runs/`、`logs/`、`.run/` | 分别存放实验输出、应用进程日志和本机服务进程记录与操作锁。迁移项目时请勿复用其他实例的 `.run/` |

### 2. 向量和重排模型

默认使用 `sentence_transformers`、Qwen3 Embedding、LanceDB 和可选 CrossEncoder。首次加载模型名可能访问模型仓库。离线主机需准备完整的本地路径或缓存，设置 `HF_HUB_OFFLINE=1`、`RERANK_LOCAL_FILES_ONLY=true` 和 `RERANK_DOWNLOAD_IF_MISSING=false`。缺少重排权重可显式设置 `RERANK_ENABLE=false`。缺少嵌入模型会阻断建索引和检索。已有本地 KaLM 权重可按[切换检索模型](model_deployment.md#切换检索模型)配置。

### 3. 生成和设备

选择 `LLM_PROVIDER=api` 或 `LLM_PROVIDER=local`，按[模型部署手册](model_deployment.md)设置目标，并先验收一次生成。应用和模型服务在不同终端运行。小规模验收可在 `.env` 中使用以下本机设置，禁用模拟回答以免掩盖模型故障。

```dotenv
APP_HOST=127.0.0.1
GATEWAY_LISTEN_HOST=127.0.0.1
FRONTEND_HOST=127.0.0.1
PYTHON_DISABLE_CUDA=true
EMBEDDING_DEVICE=cpu
RERANK_DEVICE=cpu
CHAT_ENABLE_MOCK_FALLBACK=false
```

若使用 GPU，按[设备分配](model_deployment.md#设备分配)同步修改 CUDA 可见性与设备名。上面的 CPU 设置只影响业务 Python 进程。

## 初始化数据库

初始化脚本使用 TCP 连接。必须明确填写 `MYSQL_PASSWORD`，为空时脚本会在连接 MySQL 前停止。代码和模板均不提供默认密码。先确认目标主机、库名与账号。对已有库先备份并检查升级脚本，尤其留意外键和状态回填。使用隔离测试库可避免污染原业务数据。默认脚本使用应用账号创建数据库、写表和执行迁移。若额外提供不同的 `MYSQL_ADMIN_USER` 与 `MYSQL_ADMIN_PASSWORD`，脚本会建库、按需创建 `'应用账号'@'%'`，向它授予目标库的全部权限，然后改用应用账号执行 SQL。已有同名账号的密码不会被重设。受控环境可由管理员预先按部署策略建库、授权和执行相同脚本中的 SQL。

```bash
bash scripts/init_db.sh
```

[初始化脚本](../scripts/init_db.sh)先执行 [init.sql](../application/db/init.sql)，再按文件名依次执行 `application/db/[0-9][0-9][0-9]_*.sql`。每次运行都会遍历这些文件。当前内容如下。

| 顺序 | 主要作用 |
| --- | --- |
| [001](../application/db/001_schema_upgrade.sql) | 消息元数据、文档用户索引及关联外键 |
| [002](../application/db/002_schema_upgrade.sql) | 更新时间、任务与会话索引、会话摘要的消息水位 |
| [003](../application/db/003_schema_upgrade.sql) | `request_metrics` 请求观测表 |
| [004](../application/db/004_create_agent_tables.sql) | `agent_runs`、`agent_steps`、`agent_tool_calls` 三张追踪表 |
| [005](../application/db/005_schema_upgrade.sql) | 用户长期记忆、消息水位和更新时间 |
| [006](../application/db/006_lancedb_index_status.sql) | 文档和切片的向量状态及相关索引，依据已有记录回填部分状态 |
| [007](../application/db/007_create_vector_index_jobs.sql) | `vector_index_jobs` 向量索引作业表 |

## 初始化后的表结构检查

用配置中的应用账号执行只读检查。以下命令使用独立子 Shell，避免把密钥导出到后续会话。

```bash
(
  source scripts/env.sh
  load_dotenv "$PWD/.env"
  MYSQL_PWD="$MYSQL_PASSWORD" mysql -h "$MYSQL_HOST" -P "$MYSQL_PORT" \
    -u "$MYSQL_USER" "$MYSQL_DATABASE" <<'SQL'
SELECT DATABASE();
SHOW TABLES;
SHOW TABLES LIKE 'agent_%';
SHOW COLUMNS FROM user_account LIKE 'memory_message_id';
SHOW COLUMNS FROM sessions LIKE 'summary_message_id';
SHOW COLUMNS FROM documents LIKE 'index_status';
SHOW COLUMNS FROM doc_chunks LIKE 'embedding_status';
SHOW COLUMNS FROM doc_chunks LIKE 'vector_index_status';
SHOW TABLES LIKE 'request_metrics';
SHOW TABLES LIKE 'vector_index_jobs';
SQL
)
```

全新库应有基础表和 3 张 Agent 表。迁移中断时先看报错文件和已生效的 DDL，修正权限或原有数据关系再继续。表结构检查通过后仍需验证实际的 LanceDB 文件。

## 启动与首轮验收

在模型和数据库就绪后启动应用。下列探测地址对应默认端口。`start_all.sh` 启动 API 时先检查 OpenAPI 页面，Worker 只检查进程存活。

管理器与两个 E2E 脚本会按监听主机和端口推断访问地址。自定义端口时请在各次命令中使用同一套 `APP_PORT`、`GATEWAY_LISTEN_PORT` 和 `FRONTEND_PORT`。显式填写的 `PYTHON_BASE_URL`、`GATEWAY_BASE_URL`、`FRONTEND_BASE_URL` 优先，切换端口后请核对旧的覆盖值。下列直接调用 `curl` 的命令需同步替换为实际地址。

```bash
START_FRONTEND=true bash scripts/start_all.sh start
bash scripts/start_all.sh status
curl -sS --max-time 8 http://127.0.0.1:8000/internal/health
curl -sS --max-time 8 http://127.0.0.1:8080/health
curl -fsS -o /dev/null http://127.0.0.1:5173/
```

1. 两个健康接口应返回 HTTP 200，`data.ok` 为真。网关聚合检查限时 5 秒，依赖异常返回 503 并标出失败项。健康接口不覆盖模型、向量索引或 Worker 实际消费。
2. 在允许写入的测试环境运行 `bash scripts/start_all.sh e2e ./README.md`。该流程会新建用户、文档、会话、消息、任务和索引，可能产生远端推理费用。核对解析和向量化任务、助手正文、引用及监控。命令通过仍需检查是否命中上下文、是否真正调用了模型。
3. 浏览器打开工作台，切换到该用户，确认刷新后可找回会话。对已索引资料发起一次普通流式问答和一次 Agent 问答。检查终止事件、重载后的回答与引用，并回查 Agent 运行记录。
4. 修改配置后重启对应进程，切换检索模型需同步重启 API、Worker 并重建索引。操作命令见[脚本速查](../scripts/README.md)。

## 从症状定位故障

| 现象 | 先看哪里 | 下一步 |
| --- | --- | --- |
| 管理器提示 `unverified` | `.run/<service>.pid` 和 [进程核验步骤](../scripts/README.md) | 服务名、进程启动时刻、系统启动标识、项目路径或进程组身份不匹配时，脚本会拒绝管理该进程。先核实旧服务是否还在运行，避免凭 PID 停止进程 |
| Gateway 配置失败或提示 `No database is supported by drogon` | `build/gateway/CMakeCache.txt` 中的 `Drogon_DIR` | 选择带 MySQL、Redis 的构建，换新构建目录后重编并做健康检查 |
| 网关 503 或启动探测超时 | `logs/gateway.log`、`/internal/health` | 分开验证 MySQL、Redis、`PYTHON_BASE_URL`。检查 Celery 两个 URL 是否同步更新 |
| 工作台可打开，接口 401、429 或 502 | 浏览器 Network、`logs/gateway.log`、`logs/api.log` | 核对网关密钥、限流、`VITE_PROXY_TARGET` 和网关到 API 的地址。回环访问可配置 `NO_PROXY=127.0.0.1,localhost` |
| 任务一直等待 | `logs/worker.log`、`GET /v1/tasks/{id}` | 对照 broker、结果后端、共享上传路径。解析成功后继续检查 `data.meta.embedding_task_id` |
| 向量化失败或检索 409 | Worker 的模型加载日志、`GET /internal/lancedb/status?doc_id=实际编号` | 核对表、模型标识、维度、可见设备、离线缓存和索引状态 |
| 有回答但模型日志为空 | 消息元数据、命中数、重排状态 | 普通问答缺少上下文可能直接返回提示。关闭 `CHAT_ENABLE_MOCK_FALLBACK`，必要时关闭 `RERANK_FALLBACK_TO_RECALL` 暴露重排失败 |
| SSE 卡住或续传失败 | 浏览器事件流、网关和 API 日志 | 普通流式请求与 Agent 流式请求均由 API 执行。关闭中间代理缓冲，核对 `Last-Event-ID`、运行标识和 API 进程是否变化 |

普通 Chat 首次请求保存网关响应头 `X-User-Message-ID`。续传使用相同 `session_id`、`user_message_id`、文档范围与 `top_k`。Agent 首次及续传均携带同一 `trace_id` 和一致的问题正文。应用 SSE 以 `done` 或 `error` 结束，`done` 到达前已保存最终消息和引用。完成后的缓存位于 API 进程内，两个流模块各自最多保留 128 条，时限 15 分钟。进程重启、切换实例、超时或淘汰可能导致续传失效。遇到过期错误先查询会话和运行记录，避免自动重发新请求产生重复消息。
