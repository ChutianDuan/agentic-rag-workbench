# 验证指南

[技术手册](README.md) · [启动脚本](../scripts/README.md) · [工作台操作](workbench.md) · [实验压测](performance_test_guide.md)

## 1. 建立隔离边界

在工程根执行。准备应用开发依赖、训练测试的可选依赖和前端锁文件所需环境。Python 单元测试通过 [conftest.py](../tests/conftest.py) 拦截实际 PyMySQL 与 Redis TCP 客户端连接，数据库行为使用内存表或测试替身。真实联调另建独立数据库实例或空库、Redis 和文件目录。核对两个 Celery URL、网关的监听地址、API 地址和模型端点。避免在已有业务库、队列或历史结果中执行写入式测试。

```bash
export HF_HUB_OFFLINE=1
CUDA_VISIBLE_DEVICES='' bash scripts/ci_smoke.sh
ctest --test-dir "${GATEWAY_BUILD_DIR:-build/gateway}" --output-on-failure
```

[CI 脚本](../scripts/ci_smoke.sh)检查 Python 编译、pytest 和 Shell 语法。存在 npm 时，执行前端 lint、Node 测试和含类型检查的生产构建。C++ 测试需提前启用 `BUILD_TESTING` 并编译，详见[构建网关](environment.md#构建带数据库支持的网关)。检查跳过项的原因，尤其是训练、PEFT、LanceDB 和本机原生依赖。

### 按改动选择短回归

```bash
python -m pytest -q tests/training tests/test_intent_router.py
python -m pytest -q tests/evaluation
python -m pytest -q tests/test_upload_paths.py tests/test_task_submission.py tests/test_ingest_handoff.py tests/test_lancedb_maintenance.py
python -m pytest -q tests/test_chat_resumable_stream.py tests/test_agent_streaming_service.py tests/test_answer_persistence.py
npm --prefix application/frontend run typecheck
npm --prefix application/frontend test
```

[前端测试](../application/frontend/tests/client.test.mjs)用 Vite 直接加载项目实现，覆盖 UTF-8 分片、CRLF、半帧、续传头、服务错误、报告解析与统计。C++ 的[本地上游](../application/gateway/tests/http_upstream.py)提供可控的连接中断、错误响应和任务回执，测试不需要生产密钥。

## 2. 运行真实小样本

先核对[服务依赖](environment.md#启动与首轮验收)和[生成模型](model_deployment.md#服务验收)，确保 `CHAT_ENABLE_MOCK_FALLBACK=false`，确认当前模型与预期相符。选择工作台说明中的短文档，在独立环境执行下面的操作。初始化会写库，联调会新建用户、资料、任务和消息。

```bash
bash scripts/init_db.sh
bash scripts/init_db.sh
START_FRONTEND=true bash scripts/start_all.sh start
bash scripts/start_all.sh status
read -r -p '短测试文档路径 ' sample
TOP_K=3 QUERY_TEXT='验收小组和备份要求是什么？' bash scripts/start_all.sh e2e "$sample"
```

两次初始化后的表结构应一致。检查父子任务均已成功、`index_status=indexed`、助手消息已保存，引用归属于该文档。脚本用首条引用做内部检索，检查片段能否回查，并核对监控概览的业务状态及系统、服务、吞吐字段。判断检索好坏还需使用[独立标注](monitoring_metrics.md#用人工标注核对检索)。

## 3. 验证服务契约

| 场景 | 操作 | 通过条件 |
| --- | --- | --- |
| 非流式错误 | 无效 ID、重复用户、缺少必要字段、未登记路径 | HTTP 状态符合语义，响应始终有 `code/message/data` |
| 权限与限流 | 用配置过密钥的隔离实例，检查预检、缺少凭据、合法凭据和超额 | 预检允许实际方法，错误结构及 `Retry-After` 符合[网关说明](gateway_auth_rate_limit.md) |
| 用户范围 | 分别给两个用户导入不同资料，按指定文档问答，切换账号 | 不搜索其他用户的文档，不把非法范围扩成全量 |
| 普通流、Agent 流 | 按[续传步骤](api.md#5-sse-与断线续传)在完整业务帧后断开 | 后台继续生成，重连从下一个编号开始，重复回放不增加消息 |
| 游标失效 | 用不存在的消息或运行标识发送有游标的续传 | 明确返回错误，历史无新增问题 |
| 结果落库 | 收到 `done` 后读取同一会话 | 回答正文与拼接增量一致，最终消息编号和引用数匹配 |
| 异步投递 | 分别模拟确定拒绝、丢失回执 | 未知结果保留排查编号，不误删已交给 Worker 的文档 |

## 4. 浏览器逐页检查

至少检查桌面、平板和手机，宽度可取 1440、1024、768、390、320 像素。每次到达新页面先核对主标题、选中导航、实际数据、控制台、资源请求、焦点与整页宽度。等监控请求完成后再截图，加载中的空页面无法验证表格宽度。具体流程见[工作台操作](workbench.md)。

| 页面 | 需要实际操作的流程 |
| --- | --- |
| 微调 | 悬停曲线、切换指标、展开记录、校验非法超参、复制训练命令、导入 Trainer 状态并恢复 |
| 评估 | 四类报告、K 值和并发切换、CSV 下载、缺字段和同名报告连续导入 |
| 设置 | 验证连接、创建并切换用户、处理重名和无效 ID、确认密钥未持久化 |
| 文档 | 导入、查看子任务、按文件名搜索、打开详情、取消删除后仅删除测试文件 |
| 问答 | 新会话、三种模式、指定文件、失效范围、打开引用、查看轨迹、切换用户和未完成消息回读 |
| 任务 | 暂停轮询、过滤任务、打开详情及子任务、恢复刷新 |
| 监控 | 等待两个以上采样点，切换 CPU、GPU、QPS 与采集耗时，检查窄屏表格 |

保存截图和去敏后的结论。记录端口、浏览器版本、窗口尺寸、依赖版本、可见设备和实际运行的模型，区分离线回归、真实推理与历史数据复盘。只停止本次启动的服务。
