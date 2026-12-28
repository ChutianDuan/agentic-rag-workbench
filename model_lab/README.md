# Model Lab

在一个工程里准备数据、微调检索和意图模型、评测模型表现，再把选定模型接入知识问答。工作台同时展示历史实验和当前服务状态，训练与评测由可复现的命令行入口执行。

[文档导航](docs/README.md) · [架构](docs/architecture.md) · [环境配置](docs/environment.md) · [工作台](docs/workbench.md) · [API](docs/api.md) · [验收指南](docs/validation.md)

## 从目标出发

| 目标 | 实现 | 实践 |
| --- | --- | --- |
| 模型微调 | [training/retrieval](training/retrieval/) · [training/intent_router](training/intent_router/) | [从语料构建三元组与两阶段 LoRA](docs/retrieval_training.md) · [Qwen 意图路由训练](docs/intent_training.md) |
| 模型测试与评估 | [evaluation](evaluation/) | [生成性能、逻辑推理与服务评测](docs/model_evaluation.md) · [实验压测](docs/performance_test_guide.md) |
| 模型应用与部署 | [知识问答](application/rag/) · [网关](application/gateway/) · [工作台](application/frontend/) · [数据库](application/db/) | [模型接入与部署](docs/model_deployment.md) · [Agent 运行过程](docs/agent.md) · [监控](docs/monitoring_metrics.md) |

`model_lab/` 是唯一工程根，下文命令均在此目录运行。原 Qwen 和 NLP 的代码已按功能合并，模型、数据、检查点和原始报告见[本地资源清单](assets/README.md)。本机权重与业务数据库不随 Git 提交。

## 快速体验

### 浏览实验记录

使用 Node.js 22.13 以上的 22.x 和 npm。首次安装依赖后可只启动工作台。

```bash
npm --prefix application/frontend ci
npm --prefix application/frontend run dev -- --host 127.0.0.1
```

打开终端显示的地址，通常为 [本地工作台](http://127.0.0.1:5173/)。在“模型微调”切换损失、验证准确率和学习率，在“测试评估”查看不同 K 值、吞吐与首字延迟。离线可导入本机训练日志和支持的 JSON 报告。浏览器关闭后不保留导入内容。问答、文档、任务和监控需要连接真实网关。

### 准备一次实验

各训练方向独立管理依赖。按对应实践文档创建环境，将资源放入 `assets/` 或导出 `MODEL_ASSETS_DIR`。用以下入口检查参数，再从工作台复制命令或执行文档中的小样本流程。

```bash
python -m training.retrieval --help
python -m training.intent_router.data --help
python -m training.intent_router.train --help
python -m evaluation.benchmark_vllm --help
python -m evaluation.benchmark_rag --help
```

两条微调流程基于现有 LoRA 实现。部署支持使用本地预训练权重、已量化的 FP8 模型和兼容的远端生成接口。没有独立的全量训练、QLoRA 或自行转换量化权重的流程。生成模型、检索编码器和二分类路由的权重各有用途，指标也要分别解释。

### 启动应用

1. 按[运行环境](docs/environment.md)准备 MySQL、Redis、Python、前端依赖和带 MySQL、Redis 支持的 Drogon 网关。若单独启动过开发前端，请选择复用该进程或先停止该终端的前端。
2. 从 [`.env.example`](.env.example) 创建本工程的 `.env`。填写数据库、队列、模型和地址。启动脚本仅加载工程根配置，已导出的环境变量优先。请勿提交凭据。
3. 按[部署指南](docs/model_deployment.md)选择 `LLM_PROVIDER=api` 或 `local`。本地模式单独启动 vLLM，确认模型名、工具协议和设备映射。问答还需准备 Embedding 与可选重排模型。
4. 若按[构建指南](docs/environment.md#构建带数据库支持的网关)选择了独立构建目录，启动前导出 `GATEWAY_BUILD_DIR`，例如 `export GATEWAY_BUILD_DIR=build/gateway-native`。首次对目标库执行初始化时确认库名和权限。下列命令中初始化会写库，开发前端由管理脚本启动。

```bash
bash scripts/init_db.sh
START_FRONTEND=true bash scripts/start_all.sh start
bash scripts/start_all.sh status
curl -sS http://127.0.0.1:8080/health
```

“工作台设置”中验证连接并创建用户，在“文档库”上传短文档，等解析和向量化两个任务完成后进入“知识问答”。[逐页示例](docs/workbench.md)给出可复核的问题、片段和回答。服务管理命令见[脚本速查](scripts/README.md)。

## 如何判断结果

| 观察 | 数据来源与解释 |
| --- | --- |
| 基座、阶段 1、阶段 2 的 Recall@1 分别为 72.96%、82.22%、88.48% | [历史检索复评](docs/retrieval_training.md)，1,727 个查询、3,445 个候选。更换候选池需重新评估 |
| 700 道 K&K 题中答对 56 道，632 道达到长度上限 | [历史推理评测](docs/model_evaluation.md)，应同时报告全量分母与未截断子集 |
| 两步路由训练可保存、加载并响应服务请求 | [意图微调](docs/intent_training.md)，小样本用于验证执行路径。上线前要独立评估误路由和调用成本 |

## 回归检查

```bash
bash scripts/ci_smoke.sh
ctest --test-dir "${GATEWAY_BUILD_DIR:-build/gateway}" --output-on-failure
```

C++ 测试需先完成对应构建。仅在可写的测试环境中执行 `bash scripts/start_all.sh e2e ./README.md`，它会创建用户、上传文档并调用生成服务。完整检查、截图复核步骤和验收边界见[验收指南](docs/validation.md)。
