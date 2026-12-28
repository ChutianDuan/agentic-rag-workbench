import history from "./history.json";
import { booleanValue, count, list, numberValue, record } from "./read";

export const categories = [
  ["retrieval", "检索质量"], ["performance", "推理性能"], ["logic", "逻辑推理"], ["router", "意图路由"],
] as const;
export type Category = typeof categories[number][0];

function readRetrieval(input: Record<string, unknown>) {
  const triplets = record(input.triplet_level);
  const results = record(input.pseudo_retrieval);
  const info = record(input.evaluation);
  const names = { base: "基座模型", stage1: "阶段 1", lora: results.stage1 ? "阶段 2" : "LoRA" };
  const models = Object.entries(names).filter(([k]) => k !== "stage1" || results.stage1)
    .map(([key, name]) => {
      const raw = record(results[key]);
      const scores: Record<string, number> = {};
      for (const [k, v] of Object.entries(raw)) {
        if (/^(Recall|MRR|NDCG)@[1-9]\d*$/.test(k)) scores[k] = numberValue(v, 1);
      }
      return { name, scores, accuracy: numberValue(record(triplets[key]).triplet_accuracy, 1) };
    });
  const cuts = Object.keys(models[0].scores).filter((k) => k.startsWith("Recall@"))
    .map((k) => k.slice(7))
    .filter((k) => models.every(({ scores }) => ["Recall", "MRR", "NDCG"].every((m) => m + "@" + k in scores)));
  if (!cuts.length) throw new Error("模型间没有共用的 Recall、MRR 和 NDCG 截断点。");
  return { models, cuts, queries: count(info.num_queries), documents: count(info.num_docs) };
}

function optionalMetric(value: unknown) {
  return value == null ? null : numberValue(value);
}

function readPerformance(input: Record<string, unknown>) {
  const groups = input.suites ? record(input.suites) : { cases: input.cases };
  const titles = { concurrency: "并发扩展", ttft: "首字延迟", generation: "生成性能", max_context: "长上下文", cases: "自定义矩阵" };
  const skipped: string[] = [];
  const results = Object.entries(titles).flatMap(([key, label]) => {
    const group = groups[key];
    if (group === undefined) return [];
    if (Array.isArray(group) && !group.length) {
      skipped.push(label);
      return [];
    }
    const rows = list(group).map((row) => {
      const latency = record(row.latency_seconds);
      const ttft = record(row.ttft_seconds);
      const requests = count(row.request_count);
      const ok = count(row.success_count);
      if (ok > requests) throw new Error("成功数超过请求总数。");
      return { concurrency: count(row.concurrency), input: count(row.calibrated_prompt_tokens),
        tps: numberValue(row.output_tokens_per_second), requests, ok,
        first: optionalMetric(ttft.p50), p50: optionalMetric(latency.p50), p95: optionalMetric(latency.p95) };
    });
    return [{ key, label, rows }];
  });
  if (!results.length) throw new Error("没有找到 vLLM 测试用例。");
  return { groups: results, skipped, failures: Array.isArray(input.failures) ? input.failures.length : 0 };
}

function readRouter(input: Record<string, unknown>) {
  const runs = record(input.runs);
  const items = ["baseline", "adapter"].filter((key) => runs[key]).map((key) => {
    const row = record(record(runs[key]).summary);
    const matrix = record(row.confusion_matrix_rows_are_truth);
    const cells = ["small", "large"].map((name) => {
      const truth = record(matrix[name]);
      return [count(truth.small), count(truth.large)];
    });
    const n = count(row.sample_count);
    if (n !== cells.flat().reduce((sum, v) => sum + v, 0)) throw new Error("混淆矩阵与样本总数不符。");
    return { name: key === "baseline" ? "基座模型" : "LoRA 适配器", cells, n,
      f1: numberValue(row.macro_f1, 1), fallback: count(row.fallback_count),
      risk: row.large_misrouted_to_small_rate == null ? null : numberValue(row.large_misrouted_to_small_rate, 1),
      small: numberValue(row.small_routing_rate, 1), p95: optionalMetric(row.latency_ms_p95) };
  });
  if (!items.length) throw new Error("没有找到路由质量报告。");
  return { items, provisional: booleanValue(input.provisional_labels) };
}

function readLogic(input: Record<string, unknown>) {
  const group = (name: string) => ({ name, count: 0, correct: 0, truncated: 0, failed: 0, completeCorrect: 0, valid: 0 });
  const overall = group("全部");
  const difficulty = new Map<string, ReturnType<typeof group>>();
  const condition = new Map<string, ReturnType<typeof group>>();
  for (const row of list(input.requests)) {
    const n = String(count(row.num_people));
    if (typeof row.condition !== "string") throw new Error("每题需要提供测试条件。");
    const kind = row.condition;
    if (!condition.has(kind)) condition.set(kind, group(kind));
    if (!difficulty.has(n)) difficulty.set(n, group(n));
    const ok = booleanValue(row.request_ok);
    const truncated = row.finish_reason === "length";
    const right = ok && booleanValue(row.puzzle_correct);
    for (const g of [overall, difficulty.get(n)!, condition.get(kind)!]) {
      g.count++;
      if (!ok) g.failed++;
      else if (truncated) g.truncated++;
      if (right) g.correct++;
      if (ok && booleanValue(row.valid_output)) g.valid++;
      if (right && !truncated) g.completeCorrect++;
    }
  }
  return { overall, difficulty: [...difficulty.values()].sort((a, b) => +a.name - +b.name), condition: [...condition.values()] };
}

export const reports = {
  retrieval: readRetrieval(history.retrieval),
  performance: readPerformance(history.performance),
  logic: history.logic,
  router: readRouter(history.router),
};

export function readReport(input: unknown) {
  const data = record(input);
  if (data.pseudo_retrieval) return { key: "retrieval" as const, value: readRetrieval(data) };
  if (data.suites || data.cases) return { key: "performance" as const, value: readPerformance(data) };
  if (data.runs) return { key: "router" as const, value: readRouter(data) };
  if (data.requests) return { key: "logic" as const, value: readLogic(data) };
  throw new Error("支持 compare_summary、vLLM 矩阵、K&K 或路由质量 JSON 报告。");
}
