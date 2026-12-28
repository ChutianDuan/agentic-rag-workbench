import { useState } from "react";
import { CopyButton, Modal, Selector } from "../components/common/Controls";
import { stages } from "./training";

function RetrievalCommand() {
  const [stage, setStage] = useState<"1" | "2">("1");
  const [config, setConfig] = useState(stages[0].config!);
  const [devices, setDevices] = useState("2");
  const [output, setOutput] = useState("stage1");
  const valid = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/.test(output) &&
    Number.isInteger(config.num_epochs) && config.num_epochs > 0 &&
    config.learning_rate > 0 && config.learning_rate < 1;
  const base = stage === "1";
  const launcher = devices === "2" ? "CUDA_VISIBLE_DEVICES=4,5 torchrun --nproc_per_node=2" : "CUDA_VISIBLE_DEVICES=4 python";
  const command = `run_dir="\${RUN:-runs/retrieval}" && \\
${launcher} -m training.retrieval train \\
  --model-name ${base ? '"${MODEL_ASSETS_DIR:-assets}/models/kalm_embedding"' : '"$run_dir/stage1/final"'} \\
  --train-path "$run_dir/split/${base ? "train_triplet_train" : "stage2_train_mixed"}.jsonl" \\
  --valid-path "$run_dir/split/train_triplet_valid.jsonl" \\
  --output-dir "$run_dir/${output}" --run-name kalm-${output} \\
  --num-epochs ${config.num_epochs} --learning-rate ${config.learning_rate} \\
  --per-device-train-batch-size ${config.per_device_train_batch_size} --grad-acc-steps ${config.grad_acc_steps} \\
  --per-device-eval-batch-size ${config.per_device_train_batch_size * 2} --triplet-margin ${config.triplet_margin}`;
  return (
    <>
      <Selector label="微调阶段" value={stage} variant="segmented" options={[["1", "基础微调"], ["2", "难负例微调"]]}
        onChange={(next) => { setConfig(stages[Number(next) - 1].config!); setOutput("stage" + next); setStage(next); }} />
      <div className="form-grid">
        <label>训练轮数<input type="number" min="1" step="1" value={config.num_epochs || ""}
          onChange={(e) => setConfig({ ...config, num_epochs: Number(e.target.value) })} /></label>
        <label>学习率<input type="number" min="0" max="1" step="any" value={config.learning_rate || ""}
          onChange={(e) => setConfig({ ...config, learning_rate: Number(e.target.value) })} /></label>
        <label>训练设备<select value={devices} onChange={(e) => setDevices(e.target.value)}>
          <option value="2">双卡 · DDP</option><option value="1">单卡 · CUDA</option>
        </select></label>
        <label>输出目录名<input value={output} maxLength={64} onChange={(e) => setOutput(e.target.value)} /></label>
      </div>
      <p className="hint">{base ? "请先完成数据切分。" : "需要 stage1/final 适配器和难负例混合训练集。"}
        实验目录取自 RUN，默认 runs/retrieval。读取 split/ 下的数据，非空输出目录会被拒绝。</p>
      {valid ? <CommandPreview command={command} /> : <p role="alert">轮数应为正整数，学习率介于 0 与 1 之间。目录名以字母或数字开头，可包含下划线和短横线。</p>}
    </>
  );
}

function IntentCommand() {
  const [mode, setMode] = useState<"smoke" | "full">("smoke");
  const smoke = mode === "smoke";
  const input = smoke ? "training/intent_router/examples.jsonl" : '"${INTENT_DATA:?请先指定标注数据的 JSONL 路径}"';
  const command = `mkdir -p runs/intent_router && \\
run_dir=$(mktemp -d runs/intent_router/manual-XXXXXXXX) && \\
python -m training.intent_router.data \\
  --input ${input} --output "$run_dir/splits" && \\
${smoke ? "CUDA_VISIBLE_DEVICES=''" : "CUDA_VISIBLE_DEVICES=4"} python -m training.intent_router.train \\
  --data "$run_dir/splits" --output "$run_dir/training" \\
  --device ${smoke ? "cpu --smoke" : "cuda:0"}`;
  return (
    <>
      <Selector label="训练模式" variant="segmented" options={[["smoke", "两步检查"], ["full", "正式训练"]]} value={mode} onChange={setMode} />
      <p className="hint">命令会新建工作目录并切分数据。
        {smoke ? "使用 20 条内置样本。两步 CPU 训练只验证权重更新。" :
          "先将 INTENT_DATA 设为业务标注 JSONL 文件路径。正式训练使用单卡 BF16，训练 3 轮。"}</p>
      <CommandPreview command={command} />
    </>
  );
}

export function CommandPreview({ command }: { command: string }) {
  return (
    <div className="command">
      <div className="section-heading"><strong>在项目根目录执行</strong><CopyButton value={command} label="复制命令" /></div>
      <pre><code>{command}</code></pre>
    </div>
  );
}

export function TrainingConfig({ intent, onClose }: { intent: boolean; onClose: () => void }) {
  return (
    <Modal title={intent ? "配置意图路由训练" : "配置检索微调"} onClose={onClose}>
      {intent ? <IntentCommand /> : <RetrievalCommand />}
    </Modal>
  );
}
