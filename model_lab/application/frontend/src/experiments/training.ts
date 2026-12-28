import samples from "./history.json";
import { booleanValue, count, list, numberValue, record } from "./read";

export const metrics = [
  ["loss", "训练损失"], ["accuracy", "验证准确率"], ["rate", "学习率"],
] as const;
export type TrainingMetric = typeof metrics[number][0];
export type Point = { step: number; value: number };
export type TrainingRun = ReturnType<typeof readTraining> & {
  name: string;
  source: string;
  samples?: number;
  config?: typeof samples.training[number]["config"];
};

export function trainingTick(value: number, metric: TrainingMetric) {
  if (metric === "accuracy") return +(value * 100).toFixed(3) + "%";
  const tick = Number(value.toPrecision(3));
  if (tick && (metric === "rate" || tick < 0.0001 || tick >= 10000)) return tick.toExponential();
  return metric === "loss" && tick === 0 ? "0.00" : String(tick);
}

export function readTraining(input: unknown) {
  const data = record(input);
  if (!Array.isArray(data.log_history)) throw new Error("检索微调需要 Hugging Face Trainer 的 trainer_state.json。");
  const series: Record<TrainingMetric, Point[]> = { loss: [], accuracy: [], rate: [] };
  const rows = list(data.log_history);
  if (rows.length > 100000) throw new Error("训练日志超过 10 万行，请先按步数抽样。");
  const steps = count(data.global_step);
  for (const row of rows) {
    const step = count(row.step);
    if (step > steps) throw new Error("日志中的步数大于 global_step。");
    const accuracy = row.eval_triplet_dev_cosine_accuracy ?? row.eval_accuracy;
    if (row.loss != null) series.loss.push({ step, value: numberValue(row.loss) });
    if (accuracy != null) series.accuracy.push({ step, value: numberValue(accuracy, 1) });
    if (row.learning_rate != null) series.rate.push({ step, value: numberValue(row.learning_rate) });
  }
  for (const points of Object.values(series)) points.sort((a, b) => a.step - b.step);
  if (!series.loss.length) throw new Error("未找到含 loss 的训练记录。");
  const best = series.accuracy.reduce<Point | undefined>((best, p) =>
    !best || p.value > best.value ? p : best, undefined);
  return {
    series, steps, best,
    last: series.loss[series.loss.length - 1],
    maxSteps: data.max_steps == null || data.max_steps === -1 ? undefined : count(data.max_steps),
  };
}

export const stages: TrainingRun[] = samples.training.map(({ name, source, samples, config, ...data }) =>
  ({ name, source, samples, config, ...readTraining(data) }));

export function readIntent(input: unknown) {
  const data = record(input);
  if (typeof data.base_model !== "string" || !data.training_metrics) {
    throw new Error("意图路由需要适配器目录中的 router_metadata.json。");
  }
  const summary = record(data.training_metrics);
  return {
    base: data.base_model,
    smoke: booleanValue(data.smoke_only),
    seed: count(data.seed),
    verified: data.adapter_weight_update_verified == null ? null : booleanValue(data.adapter_weight_update_verified),
    loss: numberValue(summary.train_loss),
    duration: numberValue(summary.train_runtime),
    epoch: numberValue(summary.epoch),
  };
}

export const intentSample = readIntent(samples.intent);
