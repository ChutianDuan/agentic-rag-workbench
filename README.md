# Model Lab

[进入统一工程](model_lab/README.md) · [文档导航](model_lab/docs/README.md)

项目根目录为 `model_lab/`。下文所有命令均从该目录执行。

```bash
cd model_lab
```

| 工作方向 | 入口 |
| --- | --- |
| 模型微调 | [检索向量微调](model_lab/training/retrieval/) · [意图路由微调](model_lab/training/intent_router/) |
| 测试与评估 | [评测程序](model_lab/evaluation/) · [实验分析](model_lab/docs/model_evaluation.md) |
| 应用与部署 | [知识问答与 Agent](model_lab/application/rag/) · [网关](model_lab/application/gateway/) · [工作台](model_lab/application/frontend/) |

权重、语料和历史实验见[本地资源清单](model_lab/assets/README.md)，上传文档与索引见[业务数据说明](model_lab/data/README.md)。这两类本机数据不随 Git 分发。
