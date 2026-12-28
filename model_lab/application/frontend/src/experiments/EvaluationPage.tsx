import { useState } from "react";
import { TerminalWindow, X } from "@phosphor-icons/react";
import { ImportButton, Modal, Notice, Selector } from "../components/common/Controls";
import { PageTitle } from "../components/common/PageTitle";
import { categories, readReport, reports, type Category } from "./evaluation";
import { LogicReport, PerformanceReport, RetrievalReport, RouterReport } from "./ReportViews";
import { CommandPreview } from "./TrainingConfig";

const metadata = {
  retrieval: {
    title: "KaLM-Embedding-0.5B  /  DuReader Retrieval",
    info: "依次评估基座和已训练的两份适配器。在准备数据的终端运行，实验目录取自 RUN，默认 runs/retrieval。完成后导入 evaluation/compare_summary.json。",
    command: `run_dir="\${RUN:-runs/retrieval}" && \\
CUDA_VISIBLE_DEVICES=4 python -m training.retrieval evaluate \\
  --stage1-model-path "$run_dir/stage1/final" --lora-model-path "$run_dir/stage2/final" \\
  --test-triplet-path "$run_dir/split/train_triplet_valid.jsonl" --output-dir "$run_dir/evaluation"`,
  },
  performance: {
    title: "Qwen3.5-27B-FP8  /  vLLM",
    info: "通过 VLLM_BASE_URL 指定运行中的 vLLM 服务。以下小规模测试包含 1 次预热和 8 次计量，结果可直接导入。",
    command: "python -m evaluation.benchmark_vllm \\\n  --context-lengths 128,512 --concurrencies 1,2 \\\n  --requests-per-case 2 --output-tokens 16 --top-logprobs 0",
  },
  logic: {
    title: "Qwen3.5-27B-FP8  /  Knights and Knaves",
    info: "使用固定版本的本地 K&K 缓存与 vLLM 服务。最小档也有 100 次请求，请确认模型上下文和预算。",
    command: "HF_HUB_OFFLINE=1 python -m evaluation.benchmark_kk \\\n  --profile smoke --concurrency 1 --max-tokens 2048",
  },
  router: {
    title: "Qwen2.5-0.5B-Instruct  /  意图路由",
    info: "评估底座和已归档的两步适配器，使用 60 条暂定标签样本。可将适配器路径换成自己的训练输出。",
    command: "python -m training.intent_router.evaluate --device cpu \\\n  --adapter \"${MODEL_ASSETS_DIR:-assets}/checkpoints/intent_router/smoke-20261009/training/adapter\"",
  },
};

type Imported = ReturnType<typeof readReport> & { file: string; revision: number };

export function EvaluationPage({ active }: { active: boolean }) {
  const [tab, setTab] = useState<Category>("retrieval");
  const [showCommand, setShowCommand] = useState(false);
  const [error, setError] = useState("");
  const [imported, setImported] = useState<Imported>();
  if (!active) return null;
  const source = imported?.key === tab ? imported : undefined;
  const meta = metadata[tab];
  function read(data: unknown, file: string) {
    const report = readReport(data);
    setTab(report.key);
    setImported((previous) => ({ ...report, file, revision: (previous?.revision ?? 0) + 1 }));
    setError("");
  }
  return (
    <>
      <PageTitle title="测试评估" description={source ? source.file + "  ·  本地导入" : meta.title + "  ·  历史报告"}
        action={<>
          <ImportButton label="导入报告" onRead={read} onError={setError} />
          <button className="button-primary" onClick={() => setShowCommand(true)}><TerminalWindow />评测命令</button>
        </>} />
      <Selector label="评测任务" options={categories} value={tab} onChange={(key) => { setTab(key); setError(""); }} />
      {error && <Notice onClose={() => setError("")}>{error}</Notice>}
      {source && <div className="file-info">报告仅在当前页面内存中读取
        <button className="button-quiet" onClick={() => setImported(undefined)}><X />恢复历史报告</button>
      </div>}
      <div key={source?.revision ?? tab} className="report">
        {tab === "retrieval" && <RetrievalReport data={source?.key === "retrieval" ? source.value : reports.retrieval} />}
        {tab === "performance" && <PerformanceReport data={source?.key === "performance" ? source.value : reports.performance} />}
        {tab === "logic" && <LogicReport data={source?.key === "logic" ? source.value : reports.logic} />}
        {tab === "router" && <RouterReport data={source?.key === "router" ? source.value : reports.router} />}
      </div>
      {showCommand && <Modal title="评测命令" onClose={() => setShowCommand(false)}>
        <p className="hint">{meta.info}</p><CommandPreview command={meta.command} />
      </Modal>}
    </>
  );
}
