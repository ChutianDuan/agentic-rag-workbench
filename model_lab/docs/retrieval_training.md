# DuReader 中文检索微调与评估

[项目首页](../README.md) · [文档目录](README.md) · [检索训练源码](../training/retrieval/) · [向量索引接入](#8-将检索适配器接入-rag)

检索模型需要解决两个不同的问题。一条查询能否把标注正例排在指定负例之前？放进更大的候选池后，它还能排到第几位？在 DuReader 弱监督实验中，两阶段模型都判对了 1,573 条三元组，第二阶段在候选池中的首位命中却多了 108 个。本文按执行顺序介绍如何训练、验证和解释这种差异。

```mermaid
flowchart TB
    A[清洗语料与查询] --> B[BM25 召回候选]
    B --> D[构造弱监督三元组]
    D --> E[按归一化查询切分]
    E --> F[训练集]
    E --> G[验证集]
    F --> H[阶段 1 LoRA]
    H --> I[向量挖掘难负例]
    F --> I
    F --> J[混合训练集]
    I --> J
    J --> K[阶段 2 LoRA]
    H --> K
    H --> L[基座与两阶段同口径比较]
    K --> L
    G --> L
    L --> M[排名明细与实验图表]
```

## 1. 环境、资源与入口

在统一项目根目录 `model_lab/` 执行。数据清洗、切分、内存 BM25 和简版图表只依赖 Python 标准库。模型训练、挖掘和评估请在独立 Python 3.10 环境安装[检索依赖](../training/retrieval/requirements.txt)。已有环境可以跳过前两行。

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r training/retrieval/requirements.txt
python -m training.retrieval --help
```

检索资源位于 `assets/` 下。若另行设置 `MODEL_ASSETS_DIR`，在该目录下保持表中相同的子目录结构。KaLM 基座带自定义 `modeling.py`，只使用来源可信的模型。以下命令启用离线模式。

```bash
export HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false
ASSETS_DIR=$(python -c 'from project_paths import ASSETS_DIR; print(ASSETS_DIR)')
mkdir -p runs/retrieval
```

| 位置 | 内容与边界 |
| --- | --- |
| `$ASSETS_DIR/datasets/dureader_retrieval` | 原始 UTF-8 TSV。第一列为 ID，其余列拼接为文本 |
| `$ASSETS_DIR/models/kalm_embedding` | KaLM 基座、分词器、池化及自定义双向注意力代码 |
| `$ASSETS_DIR/processed/retrieval/train_valid_data` | 历史训练与验证三元组、下一阶段混合集、挖掘统计 |
| `$ASSETS_DIR/checkpoints/retrieval` | 已有适配器、检查点和训练日志，请仅作输入 |
| `$ASSETS_DIR/reports/retrieval` | 原始评估指标与逐查询排名明细 |
| `runs/retrieval/` | 新输出根目录。默认子目录为 `data/`、`split/`、`stage1/`、`stage2/`、`evaluation/`、`visualizations/` |

[路径工具](../project_paths.py)从项目根目录解析 `MODEL_ASSETS_DIR`，默认取 `assets/`。[检索命令](../training/retrieval/cli.py)对文件参数使用项目根相对路径或绝对路径。子命令默认可以串联，已有目标文件会报错，训练目录必须为空。以下示例使用独立子目录，避免影响已完成的实验。

## 2. 离线检查数据链路

无需下载数据或启动 RAG 服务。下面的三个文档和两个查询会生成四条三元组。相同查询的两个负例始终在同一划分中。

```bash
SMOKE=$(mktemp -d "$PWD/runs/retrieval/smoke.XXXXXXXX")
printf '1\talpha beta one\n2\talpha beta two\n3\talpha beta three\n' > "$SMOKE/passage_collection.tsv"
printf '1\talpha\n2\tbeta\n' > "$SMOKE/queries.train.tsv"
python -m training.retrieval clean-data --input-dir "$SMOKE" --output-dir "$SMOKE/clean"
python -m training.retrieval build-triplets --backend python-bm25 \
  --corpus-file "$SMOKE/clean/corpus.clean.tsv" --query-file "$SMOKE/clean/query.train.clean.tsv" \
  --negative-rank-start 2 --negative-rank-end 3 --negatives-per-query 2 \
  --output-triplet "$SMOKE/triplets.jsonl" --output-preview "$SMOKE/top.jsonl" \
  --output-report "$SMOKE/bm25.txt"
python -m training.retrieval split-triplets \
  --input-triplet "$SMOKE/triplets.jsonl" --output-dir "$SMOKE/split"
cat "$SMOKE/split/triplet_split_report.txt"
```

报告中的 `train_size`、`valid_size` 均为 2，`train_queries`、`valid_queries` 均为 1。缺少可选的 `queries.dev.tsv` 会显示跳过提示。所有输入文件都缺失时命令会失败。内存 BM25 会保存倒排表和文档正文，适合小语料验证。

## 3. 用原始数据构造弱监督标签

[清洗和切分](../training/retrieval/data.py)合并连续空白，剔除空 ID、过短文本和默认重复 ID。历史记录共 8,077,511 条文档，去掉 1,890 条短文本，保留 8,075,621 条。训练查询 86,395 条、开发查询 2,000 条。实验的验证查询从训练查询中留出，未使用开发查询作为人工相关性测试。

大语料使用 Pyserini 与 Lucene。为建索引与 `--backend pyserini` 准备装有 Java 和 `pyserini` 的独立 Python 环境，例如在该环境执行 `python -m pip install pyserini`。清洗、JSONL、索引与预览文件都很大，先核对磁盘余量。保留同一终端的 `RUN` 变量。

```bash
RUN=$(mktemp -d "$PWD/runs/retrieval/full.XXXXXXXX")
python -m training.retrieval clean-data \
  --input-dir "$ASSETS_DIR/datasets/dureader_retrieval" --output-dir "$RUN/data"
python -m training.retrieval to-pyserini-jsonl \
  --input-tsv "$RUN/data/corpus.clean.tsv" --output-jsonl "$RUN/corpus_jsonl/corpus.jsonl"
python -m pyserini.index.lucene \
  --collection JsonCollection --input "$RUN/corpus_jsonl" --index "$RUN/pyserini_index" \
  --generator DefaultLuceneDocumentGenerator --threads 8 \
  --storePositions --storeDocvectors --storeRaw
python -m training.retrieval build-triplets --backend pyserini \
  --index-dir "$RUN/pyserini_index" --query-file "$RUN/data/query.train.clean.tsv" \
  --output-triplet "$RUN/data/train_triplet.jsonl" --output-preview "$RUN/data/bm25_preview.jsonl" \
  --output-report "$RUN/data/triplet_report.txt"
python -m training.retrieval inspect-triplets \
  --input-triplet "$RUN/data/train_triplet.jsonl" --output-dir "$RUN/inspect"
python -m training.retrieval split-triplets \
  --input-triplet "$RUN/data/train_triplet.jsonl" --output-dir "$RUN/split" \
  --valid-ratio 0.02 --seed 42
```

在同一终端执行后续命令，保留 `RUN` 的值。工作台生成的微调与检索评估命令也从这里取实验目录，未设 `RUN` 时使用 `runs/retrieval`。直接调用 Python 子命令时，`RUN` 不会自动生效，独立实验要显式传下文的路径参数。若改过输出目录名，也要相应调整挖掘、第二阶段训练或评估时的输入。

只把待索引的语料 JSONL 放进 Pyserini 输入目录。`--storeRaw` 保留原文，检索时读取 `contents`。[BM25 模块](../training/retrieval/weak_supervision.py)默认取前 50 个候选，首位为正例，第 10 至 30 名间随机抽取一个不同文档、不同文本的负例。可配置首位分数、首二位分差和负例数量。小语料的 Python 实现按单个汉字及连续英文数字分词，按以下公式累加不同查询词的贡献。

$$
s(q,d)=\sum_{t\in q}\log\!\left(1+\frac{N-n_t+0.5}{n_t+0.5}\right)
\frac{f_{t,d}(k_1+1)}{f_{t,d}+k_1\left(1-b+b\,|d|/\overline{|d|}\right)}
$$

$N$ 为文档数，$n_t$ 为包含词 $t$ 的文档数，$f_{t,d}$ 为词频。命令默认 $k_1=0.9$、$b=0.4$。Lucene 和 Python 后端的分词与评分细节不同，跨后端比较要保留生成配置及预览。同一候选既可能包含词面重合，也可能只满足部分语义，需要抽检标注质量。

三元组 JSONL 至少需要非空的 `query`、`positive`、`negative`。抽检与切分均跳过字段缺失及正负文本相同的样本。切分按归一化查询分组，验证集取打乱后前 $\max(1,\lfloor 0.02 Q\rfloor)$ 个查询，$Q$ 为唯一查询数，至少需要两个。历史数据每条查询各一例，因此切分得到 84,668 条训练三元组和 1,727 条验证三元组。多负例时，验证三元组比例可能偏离 2%。

## 4. 训练基座适配器

切回检索训练环境。输入按查询和文档分别加前缀。查询默认使用 `Instruct: Given a query, retrieve documents that answer the query\nQuery: `，文档前缀默认空。这里的 `\n` 表示一个换行符，第二个冒号后保留一个空格。模型最大输入长度为 256 token，长文本会截断。

[训练实现](../training/retrieval/train.py)从 `TrainConfig` 读取参数。在原始线性层权重 $W_0$ 上加入低秩增量 $\Delta W=\frac{\alpha}{r}BA$。默认 `all-linear` 在 KaLM 上覆盖注意力及前馈层，秩 $r=32$、缩放参数 $\alpha=64$、dropout 为 0.05。基座冻结，可训练的 LoRA 参数保持 float32。已有适配器会继续训练其权重，使用新的优化器和学习率日程。

设归一化查询向量为 $q$，正例与负例向量为 $p,n$，每组输入形状均为 $[B,D]$，历史模型 $D=896$。余弦距离的三元组损失为

$$
s_+=q^\top p,\quad s_-=q^\top n,\qquad
\mathcal{L}=\frac{1}{B}\sum_{i=1}^{B}\max(0,m+s_{-,i}-s_{+,i}).
$$

当正例领先的分数不足 $m$ 时，这条样本仍会产生损失。以下阶段 1 命令复用历史超参。物理 GPU 4、5 对应进程内的 `cuda:0` 与 `cuda:1`，每个进程按 `LOCAL_RANK` 选择设备。

```bash
CUDA_VISIBLE_DEVICES=4,5 torchrun --nproc_per_node=2 -m training.retrieval train \
  --model-name "$ASSETS_DIR/models/kalm_embedding" --output-dir "$RUN/stage1" \
  --train-path "$RUN/split/train_triplet_train.jsonl" --valid-path "$RUN/split/train_triplet_valid.jsonl" \
  --run-name kalm-stage1 --loss-type triplet --num-epochs 2 --learning-rate 1e-4 \
  --per-device-train-batch-size 4 --per-device-eval-batch-size 8 \
  --grad-acc-steps 4 --triplet-margin 0.15 --eval-steps 500 --save-steps 500
```

| 用途 | 参数与行为 |
| --- | --- |
| 有效更新批量 | 设备数 × 每卡批量 × 梯度累积次数。阶段 1 为 $2\times4\times4=32$ |
| 三元组采样 | `--loss-type triplet` 使用每行自带的负例，同一查询配多个负例时可以进入同一批次 |
| 批内负例 | `--loss-type cached_mnrl` 使用查询和正例，按批次去重，支持跨设备负例及双向比较。训练输入可只含这两列，启用评估仍需三元组 |
| 多维训练 | `--use-matryoshka true` 可配 `--matryoshka-dims 896,512,256` 和 `--matryoshka-weights 1.0,1.0,0.5`，需要与当前向量维数匹配 |
| 精度与显存 | CUDA 默认 FP16，BF16 与 FP16 不能同时开启。显存紧张时先降低每卡批量，再提高梯度累积或开启 `--gradient-checkpointing true` |
| 最优权重 | `eval_strategy=steps`、`save_strategy=steps` 且两个间隔相同时，以 `eval_triplet_dev_cosine_accuracy` 选取最优检查点。没有评估点或间隔不匹配时，`final/` 保存末次权重 |

默认丢弃不满一批的尾部样本。小样本验证时可减小批量或设 `--dataloader-drop-last false`。批内负例训练还需足够多的互异查询和正例，否则即使保留单行尾批，也可能没有负例可用。若只跑一步，设 `--warmup-ratio 0` 避免首步学习率为零。训练器没有执行更新步或返回非有限损失时，命令报错且不会写出 `final/`。

训练目录包含 `train_config.json`、`eval_history.jsonl`、各 rank 的 `rank*_gpu_memory_log.jsonl`、`best_metric_summary.json`、`checkpoint-*` 及 `final/`。若只想检查训练逻辑，运行末节的 CPU 测试会自动创建微型 BERT，无需加载完整 KaLM。正式实验请使用 `split-triplets` 得到的独立切分。自行指定 `--train-path` 和 `--valid-path` 时，训练器不会检查查询交集，共用数据得到的验证分数无法反映泛化效果。

## 5. 挖掘难负例并继续训练

[难负例挖掘](../training/retrieval/mine.py)在训练集内部按文本去重建池，可以用 `--extra-corpus-path` 加入额外 JSONL。对每个查询，以全部已知正例的最高得分 $s^*$ 为参照，检查前 50 个候选，排除已知正例并保留满足 $0 < s^*-s_- \leq 0.15$ 的候选。默认最多取 3 个负例，不足时从原始 BM25 负例补齐。回退项会标记为 `bm25_fallback`，它们不受向量分差条件限制。混合集先放原始三元组，再追加去重后的新三元组。

```bash
CUDA_VISIBLE_DEVICES=4 python -m training.retrieval mine-hard-negatives \
  --teacher-model-path "$RUN/stage1/final" --train-triplet-path "$RUN/split/train_triplet_train.jsonl" \
  --output-hard-path "$RUN/split/stage2_train_hard.jsonl" \
  --output-mixed-path "$RUN/split/stage2_train_mixed.jsonl" \
  --output-stats-path "$RUN/split/stage2_mining_stats.json"

CUDA_VISIBLE_DEVICES=4,5 torchrun --nproc_per_node=2 -m training.retrieval train \
  --model-name "$RUN/stage1/final" --output-dir "$RUN/stage2" \
  --train-path "$RUN/split/stage2_train_mixed.jsonl" --valid-path "$RUN/split/train_triplet_valid.jsonl" \
  --run-name kalm-stage2 --loss-type triplet --num-epochs 1 --learning-rate 3e-5 \
  --per-device-train-batch-size 8 --per-device-eval-batch-size 16 \
  --grad-acc-steps 2 --triplet-margin 0.10 --eval-steps 500 --save-steps 500
```

直接运行 `train` 的默认路径和参数对应阶段 2。阶段 1 必须指定基座、原始训练文件和独立输出目录。挖掘与评估均支持 `--device cpu`。挖掘会保存全部候选和查询向量，每个查询逐一计算候选分数，时间量级约为 $O(QMD)$，其中 $M$ 为候选数。`--batch-size` 调小能降低编码过程的单批显存占用，但不会减少常驻向量的总大小。

## 6. 比较与可视化

[评估代码](../training/retrieval/evaluate.py)给每个唯一查询和候选文本分配序号，每个模型只编码这两组文本一次。三元组评估按序号恢复原来的正负配对，伪检索对整个候选池做向量点积，分数相同时优先选择先出现的候选。三组模型使用相同的查询、候选池、前缀、截断长度及归一化策略。

```bash
CUDA_VISIBLE_DEVICES=4 python -m training.retrieval evaluate \
  --base-model-path "$ASSETS_DIR/models/kalm_embedding" \
  --stage1-model-path "$RUN/stage1/final" --lora-model-path "$RUN/stage2/final" \
  --test-triplet-path "$RUN/split/train_triplet_valid.jsonl" --output-dir "$RUN/evaluation"
python -m training.retrieval visualize --run-dir "$RUN/stage2" \
  --compare-summary "$RUN/evaluation/compare_summary.json" --output-dir "$RUN/visualizations"
```

若已有历史产物，可直接从本节开始。以下第一条评估命令会重新运行三个模型。只想查看历史结果时，可直接对已保存的 `compare_summary.json` 执行最后一条出图命令。

```bash
REVIEW=$(mktemp -d "$PWD/runs/retrieval/review.XXXXXXXX")
STAGE1="$ASSETS_DIR/checkpoints/retrieval/kalm_05b_lora_triplet_ddp_v2"
STAGE2="$ASSETS_DIR/checkpoints/retrieval/kalm_05b_lora_triplet_stage2"
CUDA_VISIBLE_DEVICES=4 python -m training.retrieval evaluate \
  --base-model-path "$ASSETS_DIR/models/kalm_embedding" \
  --stage1-model-path "$STAGE1/final" --lora-model-path "$STAGE2/final" \
  --test-triplet-path "$ASSETS_DIR/processed/retrieval/train_valid_data/train_triplet_valid.jsonl" \
  --output-dir "$REVIEW/evaluation"
python -m training.retrieval visualize --run-dir "$STAGE2" \
  --compare-summary "$ASSETS_DIR/reports/retrieval/retrieval_recheck_20261211/compare_summary.json" \
  --output-dir "$REVIEW/historical"
```

- `compare_summary.json` 含验证文件 SHA-256、模型路径、版本、评估参数、分数及差值。单模型汇总为 `base_summary.json`、`stage1_summary.json` 和 `lora_summary.json`。省略 `--stage1-model-path` 时只比较基座与单个 LoRA。
- `*_pseudo_retrieval_details.jsonl` 含查询、正例序号与排名明细。`--topk 1,5,10` 影响评估截断点，`--save-topk-details 10` 控制明细深度。明细包含原文，分享时应先去除敏感内容。
- [可视化](../training/retrieval/visualize.py)按已有日志生成损失、验证、显存、模型比较图及 `metrics_summary.md`。显式指定的比较文件优先，否则在训练目录和对应评估目录中查找与模型匹配的汇总。未安装 Matplotlib 时仍可用标准库生成简版 PNG，完整数值见 Markdown。CPU 训练不会生成显存图。

| 字段 | 评估口径 |
| --- | --- |
| Triplet Accuracy | 所有三元组中满足 $s_+>s_-$ 的比例，平局记错 |
| Mean / Std Margin | $s_+-s_-$ 的均值和总体标准差 |
| Mean Positive / Negative Score | 正例和指定负例各自的平均相似度 |
| Recall@K | 沿用历史字段，统计前 K 名中至少命中一个正例的查询比例。多正例时是 Hit@K，不计算已找回正例占全部正例的比例 |
| MRR@K | 首个正例排第 $r\leq K$ 时计 $1/r$，未命中为 0，最后在所有查询上取平均 |
| NDCG@K | 对排名 $i$ 的每个相关项累加 $1/\log_2(i+1)$，除以理想排列的同类总分，再对查询取平均 |

解读指标前，先检查两类数据质量信号。

- **同分。** 每个模型的 `*_summary.json` 中，`triplet_level.num_ties` 统计正负例同分的三元组数，`pseudo_retrieval.num_top1_tied_queries` 统计至少两个候选并列首位的查询数。候选按首次出现的顺序编号，每行先取正例再取负例。同分时编号小的靠前。若只有一条三元组且模型输出完全相同，Triplet Accuracy 为 0，Recall@1 却为 1。出现大量同分时，应先排查重复文本、截断和模型输出。
- **冲突标签。** `compare_summary.json` 中的 `evaluation.num_conflicting_triplets` 统计负例在同一归一化查询下也被标成正例的行数。三元组评估保留原行，候选池评估按该查询所有正例的并集计分。非零时应核查标注和负例挖掘规则，再做模型选择。

## 7. 历史实验复盘

这些数字来自 2026 年 12 月 11 日保存的 `$ASSETS_DIR/reports/retrieval/retrieval_recheck_20261211/compare_summary.json`。三组使用相同的 1,727 条留出查询、1,727 条三元组和 3,445 篇去重候选，每个查询仅有一个 BM25 弱监督正例。历史独立评估使用 NumPy 1.26.4、PyTorch 2.6.0+cu124、Sentence Transformers 5.6.0、Transformers 4.57.6，批量 64，向量归一化、随机种子 42。验证文件 SHA-256 为 `5936a1d2fc6dd291283866490f3c117fb8841cd51decaa3c677d19257fad44fe`。

![基座和两个 LoRA 阶段的历史指标](images/retrieval/compare_metrics.png)

| 指标 | Base | 阶段 1 | 阶段 2 | 阶段 1 − Base | 阶段 2 − Base | 阶段 2 − 阶段 1 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Triplet Accuracy | 0.759699 | 0.910828 | 0.910828 | +0.151129 | +0.151129 | 0.000000 |
| Mean Margin | 0.113591 | 0.245272 | 0.208138 | +0.131681 | +0.094547 | −0.037134 |
| Std Margin | 0.161327 | 0.185804 | 0.158570 | +0.024477 | −0.002757 | −0.027234 |
| Mean Positive Score | 0.756601 | 0.525304 | 0.563910 | −0.231297 | −0.192691 | +0.038606 |
| Mean Negative Score | 0.643010 | 0.280032 | 0.355772 | −0.362978 | −0.287238 | +0.075740 |
| Recall@1 | 0.729589 | 0.822235 | 0.884771 | +0.092646 | +0.155182 | +0.062536 |
| Recall@5 | 0.972206 | 0.940938 | 0.981471 | −0.031268 | +0.009265 | +0.040533 |
| Recall@10 | 0.982050 | 0.956572 | 0.987840 | −0.025478 | +0.005790 | +0.031268 |
| MRR@1 | 0.729589 | 0.822235 | 0.884771 | +0.092646 | +0.155182 | +0.062536 |
| MRR@5 | 0.843872 | 0.873982 | 0.928170 | +0.030110 | +0.084298 | +0.054188 |
| MRR@10 | 0.845246 | 0.876023 | 0.929123 | +0.030777 | +0.083877 | +0.053100 |
| NDCG@1 | 0.729589 | 0.822235 | 0.884771 | +0.092646 | +0.155182 | +0.062536 |
| NDCG@5 | 0.877075 | 0.891069 | 0.941834 | +0.013994 | +0.064759 | +0.050765 |
| NDCG@10 | 0.880315 | 0.896082 | 0.943996 | +0.015767 | +0.063681 | +0.047914 |

### 从单条负例到整个候选池

阶段 1 的平均分差从 0.113591 提高至 0.245272，原因是指定负例分数比正例下降得更多。首位命中净增 160 次，前十命中却净减少 44 次。当某个正例得分为 0.60、指定负例得分为 0.40，而候选池中另有一篇文档得分为 0.65，这条三元组判对，正例却排不到首位。

阶段 2 相比阶段 1，指定负例均分回升 0.075740，正例均分只回升 0.038606。平均分差缩小，但 Recall@1、@5、@10 分别提高 6.25、4.05、3.13 个百分点。逐查询对齐 `*_pseudo_retrieval_details.jsonl` 可将命中变化拆分为新增和丢失。明细只保存前十名，无法判断更靠后位置的具体名次。

| 截止位置 | Base 命中 | 阶段 1 命中 | 阶段 2 命中 | Base → 阶段 1 新增 / 丢失 | 阶段 1 → 阶段 2 新增 / 丢失 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Top 1 | 1,260 | 1,420 | 1,528 | 305 / 145 | 133 / 25 |
| Top 5 | 1,679 | 1,625 | 1,695 | 13 / 67 | 71 / 1 |
| Top 10 | 1,696 | 1,652 | 1,706 | 12 / 56 | 55 / 1 |

133 个新增首位中有 119 个原来就在第 2 至第 10 名，其中 75 个原来排第 2。阶段 1 未进前十的 75 个查询中，阶段 2 找回 55 个。首位退步的 25 个查询仍在第 2 或第 3 名。下面的实例也提醒我们，单正例评估会把某些可用结果计为失败。

| 查询 | 正例名次（Base → 阶段 1 → 阶段 2） | 首位文档发生了什么变化 |
| --- | --- | --- |
| 电脑重装系统怎么弄 | 1 → 4 → 1 | 阶段 1 首位是一段安装硬盘的说明，阶段 2 把讨论用 U 盘重装系统的标注正例提回首位，内容更贴合查询要完成的操作。 |
| iphone如何关闭自动旋转 | 3 → 1 → 2 | 阶段 2 把 iPhone 7 的屏幕旋转教程排在标注的 iPhone XS 教程前。两个候选都讨论关闭旋转，首位命中判定却只认可被标注的一篇。 |

### 训练记录与选点

历史配置、最佳指标、周期验证和设备日志分别在 `$STAGE1`、`$STAGE2` 中。两轮均使用双 RTX 3090、有效批量 32、FP16、LoRA rank 32、alpha 64、dropout 0.05 和种子 42。单卡峰值取两个 rank 的较大值。

| 项目 | 阶段 1 | 阶段 2 |
| --- | ---: | ---: |
| 训练三元组 | 84,668 | 309,663 |
| Epoch | 2 | 1 |
| 学习率 | 1e-4 | 3e-5 |
| 每卡训练 batch / 梯度累积 | 4 / 4 | 8 / 2 |
| Triplet loss margin | 0.15 | 0.10 |
| 最佳验证准确率 | 0.911407 | 0.911407 |
| 最佳检查点步数 | 3,500 | 3,000 |
| 最后一次周期验证准确率 | 0.911407（步 5,000） | 0.902721（步 9,500） |
| 最后记录的训练 loss | 0.0180（步 5,250） | 0.0073（步 9,650） |
| 优化器总步数 | 5,292 | 9,677 |
| 两卡训练用时 | 3 小时 31 分 54 秒 | 3 小时 38 分 14 秒 |
| 单卡峰值显存分配 / 预留 | 6.08 / 6.33 GiB | 9.97 / 10.15 GiB |

阶段 2 在第 3,000 步和第 9,500 步的训练损失分别为 0.0083 与 0.0063，验证正确数却从 1,574 降到 1,559，因此历史复评选用第 3,000 步对应的 `final/`。训练期验证准确率与独立复评的 0.910828 来自不同计算流程，请保留各自口径。不同阶段的训练集、margin 和批量也不同，不能只用损失绝对值横向比较。

![阶段 2 的优化步数与训练损失](images/retrieval/loss_curve.png)

![阶段 2 的周期验证三元组余弦准确率](images/retrieval/eval_accuracy.png)

![阶段 2 两张 GPU 的显存记录](images/retrieval/gpu_memory.png)

### 解释边界

- **验证集参与选点。** 训练集与验证集没有重复的归一化查询，但有 531 篇验证候选文本出现在阶段 1 训练数据中。候选池有限，标签来自 BM25，不能把这组提升直接当作线上问答或全量语料的收益。
- **历史负例生成口径有差异。** `stage2_mining_stats.json` 记录 84,668 条查询、154,767 篇候选、241,414 条挖掘阶段三元组及 6,388 次回退。混合去重后保留 84,668 条原始三元组与 224,995 条向量挖掘三元组，后者占 72.66%。其中 76,443 条的历史分差大于 0.15。当前代码已经执行该阈值，重新挖掘不会严格复现旧样本数。
- **不能单独归因于难负例。** 阶段 2 还改变了学习率、margin、每卡批量和更新步数。可用同一阶段 1 检查点固定训练预算与超参，对照原始负例与混合负例，再在独立人工标注的业务数据上评估。

## 8. 将检索适配器接入 RAG

默认在线提供商仍为 `sentence_transformers`。只有显式选择 `kalm_local` 时，[Embedding 服务](../application/rag/modules/ingest/embedding_service.py)才会复用[检索模型加载器](../training/retrieval/model.py)。API 与 Worker 需要同一模型目录和兼容的 Sentence Transformers、Transformers、PEFT 版本。若现有 RAG 环境已满足其他依赖，可单独在该环境安装 `python -m pip install 'peft>=0.15.2,<1'`。此次本地验证使用 PEFT 0.15.2。

以下示例使用历史阶段 2 适配器。部署新版本时，将 `EMBEDDING_MODEL` 改成新实验的 `"$RUN/stage2/final"`，使用新的 `LANCEDB_TABLE`。基座目录同样可用。先在同一终端验证向量，不会连接 MySQL 或写入索引。

```bash
export EMBEDDING_PROVIDER=kalm_local
export EMBEDDING_MODEL="$ASSETS_DIR/checkpoints/retrieval/kalm_05b_lora_triplet_stage2/final"
export EMBEDDING_DEVICE=cpu EMBEDDING_BATCH_SIZE=1 EMBEDDING_NORMALIZE=true
export EMBEDDING_QUERY_PREFIX='Instruct: Given a query, retrieve documents that answer the query\nQuery: '
export EMBEDDING_DOCUMENT_PREFIX=''
export LANCEDB_TABLE=chunk_vectors_kalm_stage2
python - <<'PY'
import numpy as np
from application.rag.modules.ingest.embedding_service import embed_documents, embed_query, get_embedding_model_name

docs = embed_documents(["使用控制中心锁定屏幕方向。", "训练批量受梯度累积次数影响。"])
query = embed_query("如何关闭屏幕旋转")
assert docs.shape == (2, 896) and query.shape == (896,)
assert docs.dtype == query.dtype == np.float32
print(get_embedding_model_name(), docs @ query)
PY
```

上面的命令仅验证编码器。接入业务服务前，请确认目标 MySQL 已按[初始化脚本](../scripts/init_db.sh)应用[当前表结构和 001–007 迁移](../application/db/)，且 API、Worker 均使用 LanceDB 0.33 或以上的 0.x 版本。程序直接读取文档和片段的状态字段，不会在请求时探测或补建缺失的列。

1. **本地模型和依赖。** `kalm_local` 拒绝缺失目录、远端模型 ID 及远端适配器基座。加载器先读取本地基座，再加载 LoRA 权重。对于适配器配置中以 `/models/kalm_embedding` 结尾的绝对路径，始终使用 `$ASSETS_DIR/models/kalm_embedding`。该目录缺失会直接报错。其他本地模型需提供有效的基座路径。配置与权重不会被改写。模型代码在本地执行，请勿直接指定不受信任的目录。
2. **与离线评估对齐。** 默认最大输入长度 256 token。若[环境模板](../.env.example)已有 Qwen 查询前缀，需显式替换为上面的 KaLM 文本。训练、挖掘、评估命令可传 `--query-prompt "$EMBEDDING_QUERY_PREFIX" --doc-prompt "$EMBEDDING_DOCUMENT_PREFIX"`，与 API 和 Worker 共用文本处理逻辑。字面 `\n`、`\t`、`\r` 会被转成对应控制字符。以上归一化和前缀参数匹配本文实验。
3. **索引隔离。** KaLM 标识使用 `kalm_local:` 加上 64 位十六进制摘要，记录模型和基座的解析路径、顶层及编号子模块（如 `1_Pooling`）内配置和权重文件的名称、大小、修改时间，以及前缀、长度和归一化配置。它用于辨别向量空间，不提供文件完整性保证。普通提供商的短模型名保持不变，超过数据库 128 字符上限的名称会按提供商和名称生成短标识。各进程会缓存模型和 KaLM 标识，发布时请使用不可变版本路径并同步重启 API 与 Worker。
4. **重建与验证。** 在已准备好的独立环境中按[服务启动说明](../scripts/README.md)启动服务，通过 `POST /internal/lancedb/documents/{doc_id}/rebuild` 对目标文档重新编码，通过 `GET /internal/tasks/{task_id}` 跟踪任务，再检查 `GET /internal/lancedb/status?doc_id=...`。MySQL 的 `documents.index_status` 为 `indexed` 表示重建完成。检索还要求 `document_indexes` 中的类型为 `lancedb`、模型标识和维度与当前向量一致。显式请求重建失败但仍有索引记录的文档，或请求模型和维度不匹配的索引，会返回 HTTP 409。LanceDB 在写入和查询前校验固定向量维度，替换同一文档的向量时在单次合并中清理旧片段。不同模型即便维度相同也应分表处理。

关闭重排后，可以对照离线点积与在线排序。项目将 LanceDB 返回的余弦距离限制在 $[0, 2]$ 内以消除浮点舍入误差，再计算 `1 / (1 + distance)`，与离线点积的绝对分值不同。零向量无法计算余弦距离，写入或查询时会被拒绝。真实业务还应核对文档切分、长文本截断、召回深度和重排带来的变化。

## 9. 回归验证与常见问题

```bash
CUDA_VISIBLE_DEVICES='' HF_HUB_OFFLINE=1 python -m pytest -q tests/training/test_retrieval*.py tests/test_current_schema.py
```

建议在已安装 [RAG 开发依赖](../application/rag/requirements-dev.txt) 和 PEFT、datasets、accelerate 的环境运行。测试在临时目录构建微型 BERT、执行梯度更新、重载适配器，验证输入切分隔离、三模型排序、同分顺序、图表输出、并发首次加载、失败重试和 LanceDB 维度冲突的旧数据保护。缺少相关可选依赖时，相应测试会显示跳过。[数据库回归](../tests/test_current_schema.py)使用内存表和 MySQL 调用桩，覆盖失效索引、片段更新范围、混合向量维度和摘要水位。部署验收仍需按第 8 节在目标环境执行重建与查询。

| 现象 | 处理 |
| --- | --- |
| 无可用训练样本 | 检查 `triplet_report.txt`、预览和最小文档长度。小语料可降低负例起始排名 |
| 小批量训练没有更新 | 指定 `--per-device-train-batch-size 2 --grad-acc-steps 1 --dataloader-num-workers 0 --dataloader-drop-last false`，并将评估和保存间隔设为 1 |
| 历史适配器加载失败 | 核对 `adapter_config.json` 中的基座位置、PEFT 安装情况以及可信基座的自定义代码是否齐全 |
| 收到 `is_causal=False` 兼容提示 | 检查实际加载的 `model.transformers_model` 和首层注意力。此处已验证的 KaLM 自带 `modeling.Qwen2Model` 使用双向注意力，切换依赖或基座后应重新核查 |
| 已有输出冲突 | 新建实验目录，输出路径不能互相重合。旧训练和验证产物始终保留 |
