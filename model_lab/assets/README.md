# 本地资源清单

[工程首页](../README.md) · [运行环境](../docs/environment.md) · [部署与切换模型](../docs/model_deployment.md)

应用、微调和评测共用一个资源根。默认位于 `model_lab/assets/`，由 [project_paths.py](../project_paths.py) 解析。`MODEL_ASSETS_DIR` 可指定其他位置，相对路径以工程根为基准。启动脚本会加载工程根的 `.env`，直接执行 Python 模块前需在当前终端导出自定义路径。从 `model_lab/` 运行下文命令。检索训练的相对文件路径由 `project_path` 按工程根解析。其他命令从不同目录执行时，建议传入绝对路径。

**本目录仅清单随 Git 分发。** 下面记录本机整合时已有的文件。另一台机器需要自行准备相应资源，或指向已有的受控存储。只运行工作台浏览历史曲线无需下载模型。

| 来源 | 本地相对位置 | 用途 |
| --- | --- | --- |
| Qwen_LLM | `models/Qwen3.5-27B-FP8/` | 已量化分片、分词器和该模型自己的 Git LFS 仓库 |
| NLP | `models/qwen2_5_7b_instruct/`、`models/Qwen3-14B/` | 本地推理资源，7B 用于本轮服务联调 |
| Qwen_LLM | `models/Qwen2.5-0.5B-Instruct/`、`checkpoints/intent_router/smoke-20261009/` | 意图分类基座与早期小样本权重 |
| NLP | `models/kalm_embedding/` | KaLM 检索编码器基座 |
| NLP | `datasets/dureader_retrieval/` | DuReader Retrieval 原始语料 |
| NLP | `processed/retrieval/` | 清洗语料、查询、Lucene 索引、三元组与切分文件 |
| NLP | `checkpoints/retrieval/kalm_05b_lora_triplet_ddp_v2/`、`checkpoints/retrieval/kalm_05b_lora_triplet_stage2/` | 两阶段 LoRA、训练状态、日志及最终适配器 |
| NLP | `reports/retrieval/` | `triplet_only_eval/` 和 `retrieval_recheck_20261211/`，后者含模型对比与逐条排名 |
| Qwen_LLM | `reports/qwen/20261211T100909Z-dCW4AP/` | 27B 性能、K&K、意图分类离线与 HTTP 报告、当时的启动和服务日志 |
| NLP | `reports/chat/`、`reports/context/` | 早期对话压测和上下文长度实验 |

## 迁移与只读检查

整合时对两棵来源目录逐项核对。351 个资源文件中 61 个与导入暂存文件共享 inode，其余 290 个逐字节比对通过。最终位置使用原件，模型内部的版本记录、缓存、索引和锁文件随目录保留。两个旧工程目录已移除，运行时没有符号链接或路径回退。

`source-materials.tar.gz` 留存两份来源工程的历史源码、原始说明和图例等资料，仅用于溯源。工程不从中导入模块。原始日志中的绝对路径仅描述当时的实验条件。引用新实验请使用当前路径。归档 SHA-256 为 `246f57554c66c25d9a7b9bb5431635495f18f6e708c4a37bae36de89bf7d9a51`。

以下命令从 `model_lab/` 执行，不下载文件，也不加载 GPU。

```bash
python -c 'from project_paths import ASSETS_DIR; print(ASSETS_DIR)'
sha256sum assets/source-materials.tar.gz
python -m scripts.qwen_weights
python -m scripts.qwen_weights assets/models/qwen2_5_7b_instruct
python -m scripts.qwen_weights assets/models/Qwen3-14B
```

| 整合时的检查对象 | 分片数 | 分片总字节数 |
| --- | ---: | ---: |
| Qwen3.5-27B-FP8 | 11 | 30,866,882,312 |
| Qwen2.5-7B-Instruct | 4 | 15,231,271,888 |

工具核对索引文件、各分片张量名和数据末端偏移，能发现缺片、占位指针和尾部截断。它未计算每个张量的内容哈希。单文件权重和 PEFT 适配器无需这项分片检查。

## 输入和输出边界

- 新训练、评估写入新的 `runs/` 子目录，保留原始语料和历史检查点。还原历史数据前先看[检索实验](../docs/retrieval_training.md)和[意图实验](../docs/intent_training.md)中关于切分、负例和基座版本的说明。
- 在线服务的上传、LanceDB 和业务库有独立生命周期。`data/indexes/` 中原有 FAISS 实验文件保留为研究材料，在线检索使用 LanceDB。切换向量空间要同步 API 与 Worker 配置，使用新表或新目录重新建库。
- 训练曲线和报告摘要随工作台一同构建。网页导入文件只在浏览器内解析，不会改动这里的记录。历史日志可能含本机信息，公开前应单独脱敏。
