<h1 align="center"><img src="model_lab/application/frontend/public/mark.svg" width="32" height="32" alt=""> Model Lab</h1>

<p align="center">用同一个工作台查看 LoRA 训练曲线、比较检索效果，追踪 Agent 如何找到答案。</p>

<p align="center">
  <a href="#快速体验">快速体验</a> ·
  <a href="model_lab/README.md">工程指南</a> ·
  <a href="model_lab/docs/workbench.md">工作台教程</a> ·
  <a href="model_lab/docs/architecture.md">系统架构</a> ·
  <a href="model_lab/docs/api.md">API</a>
</p>

<picture>
  <source media="(max-width: 600px)" srcset="model_lab/docs/images/workbench/evaluation-mobile.png">
  <img src="model_lab/docs/images/workbench/evaluation.png" width="100%" alt="Model Lab 测试评估工作台，KaLM 基座、基础微调与难负例微调的 Recall@1 依次为 72.96%、82.22%、88.48%">
</picture>

## 两阶段 LoRA 的检索效果

在 DuReader 的 **1,727 条查询**中，KaLM-Embedding-0.5B 经基础微调（阶段 1）和难负例微调（阶段 2）后，首位命中从 1,260 次增至 **1,528 次**，Recall@1 提高了 **15.52 个百分点**。

| 指标 | 基座 | 阶段 1 | 阶段 2 |
| :--- | ---: | ---: | ---: |
| 首位命中 | 1,260 | 1,420 | **1,528** |
| Recall@1 | 72.96% | 82.22% | **88.48%** |
| Recall@10 | 98.20% | 95.66% | **98.78%** |
| MRR@10 | 0.8452 | 0.8760 | **0.9291** |
| NDCG@10 | 0.8803 | 0.8961 | **0.9440** |

两个微调阶段的三元组准确率同为 91.08%，阶段 2 仍多命中了 108 次首位结果。只检查单个负例，容易漏掉这种排名变化。

这组历史复评使用弱监督标签和同一批 **3,445 篇去重候选**，结果仅适用于该候选池。可查看[工作台数据](model_lab/application/frontend/src/experiments/history.json)、[训练曲线](model_lab/docs/images/workbench/training.png)和[逐条复核方法](model_lab/docs/history.md)。

## 快速体验

从仓库根目录运行以下命令。只浏览训练和评估记录时，准备 Node.js 22.13 以上的 22.x 和 npm 即可，无需下载模型或启动数据库。

```bash
cd model_lab/application/frontend
npm ci
npm run dev
```

打开终端显示的地址，在 **模型微调** 中切换损失和验证准确率，再进入 **测试评估 → 检索质量**，将 K 从 1 切到 10。也可[导入自己的训练日志与评估报告](model_lab/docs/workbench.md#导入自己的结果)。

## 带引用的知识问答

连接网关后，上传一份交付手册，询问验收时间、负责小组和备份策略。点击回答下方的引用可核对原文，展开右侧执行轨迹可查看检索工具、命中片段及各步骤耗时。

<picture>
  <source media="(max-width: 600px)" srcset="model_lab/docs/images/workbench/agent-mobile.png">
  <img src="model_lab/docs/images/workbench/agent.png" width="100%" alt="Agent 根据示例交付手册回答问题，下方展示来源引用，右侧展示检索、生成和保存步骤">
</picture>

[问答示例](model_lab/docs/workbench.md#复现一次带引用的回答) · [手机视图](model_lab/docs/images/workbench/agent-mobile.png) · [断线续传](model_lab/docs/api.md) · [本地部署](model_lab/docs/model_deployment.md)

## 工程导航

| 方向 | 源码与实践 |
| --- | --- |
| 微调 | [检索 LoRA](model_lab/training/retrieval/) · [意图路由](model_lab/training/intent_router/) · [数据构建与难负例挖掘](model_lab/docs/retrieval_training.md) |
| 评估 | [评测工具](model_lab/evaluation/) · [推理性能实测](model_lab/README.md#推理性能) · [评测方法](model_lab/docs/model_evaluation.md) |
| 应用与部署 | [RAG 与 Agent](model_lab/application/rag/) · [C++ 网关](model_lab/application/gateway/) · [React 工作台](model_lab/application/frontend/) · [环境配置](model_lab/docs/environment.md) |

[技术手册](model_lab/docs/README.md) · [本地资源清单](model_lab/assets/README.md) · [业务数据说明](model_lab/data/README.md) · [验收指南](model_lab/docs/validation.md)

模型权重、训练语料、上传原件与本地索引不随仓库分发。
