import { useState, type ReactNode } from "react";
import { ExportCsv, Selector } from "../components/common/Controls";
import type { reports } from "./evaluation";
import { percent, pretty } from "./read";

type Value = number | string;
type Bar = { name: string; value: number | null; label: string; tone?: string };

function Bars({ items, max, title, control, description }: {
  items: Bar[]; max?: number; title: string; control?: ReactNode; description: ReactNode;
}) {
  const total = max ?? items.reduce((n, row) => Math.max(n, row.value || 0), 0);
  return (
    <section className="panel score-panel">
      <div className="section-heading"><h2>{title}</h2>{control}</div>
      <div className="score-rows">
        {items.map((item, index) => (
          <div className="score-row" key={index}>
            <span>{item.name}</span>
            <div aria-hidden="true"><i style={{
              width: total && item.value !== null ? percent(item.value / total) : "0%",
              backgroundColor: item.tone || "var(--series)",
            }} /></div>
            <strong>{item.label}</strong>
          </div>
        ))}
      </div>
      <div className="hint">{description}</div>
    </section>
  );
}

function Results({ name, title, fields, rows }: {
  name: string; title: string; fields: string[]; rows: Value[][];
}) {
  return (
    <section className="records report-results">
      <div className="section-heading">
        <h2>{title}</h2><ExportCsv name={name} rows={[fields, ...rows]} />
      </div>
      <div className="table-wrap" tabIndex={0} role="region" aria-label={title}>
        <table>
          <thead><tr>{fields.map((label) => <th key={label}>{label}</th>)}</tr></thead>
          <tbody>
            {rows.map((row, i) => <tr key={i}>{row.map((val, j) => <td key={j}>{val}</td>)}</tr>)}
          </tbody>
        </table>
      </div>
    </section>
  );
}

const rankings = [["Recall", "Recall"], ["MRR", "MRR"], ["NDCG", "NDCG"]] as const;
export function RetrievalReport({ data }: { data: typeof reports.retrieval }) {
  const [metric, setMetric] = useState<typeof rankings[number][0]>("Recall");
  const [cut, setCut] = useState(data.cuts[0]);
  const key = metric + "@" + cut;
  const colors = ["#9199ad", "var(--teal)", "var(--series)"];
  const diff = data.models[data.models.length - 1].scores[key] - data.models[0].scores[key];
  const delta = diff === 0 ? "持平" : (diff > 0 ? "提高 " : "下降 ") + (Math.abs(diff) * 100).toFixed(2) + " 个百分点";
  return (
    <>
      <Bars title={key + " 对比"} max={1}
        items={data.models.map((model, i) => ({
          name: model.name, value: model.scores[key], label: percent(model.scores[key]), tone: colors[i],
        }))}
        control={<div className="actions">
          <Selector label="排序指标" value={metric} onChange={setMetric} variant="segmented" options={rankings} />
          <select aria-label="检索深度" className="cutoff" value={cut} onChange={(e) => setCut(e.target.value)}>
            {data.cuts.map((k) => <option key={k} value={k}>K = {k}</option>)}
          </select>
        </div>}
        description={<>在 {pretty(data.queries)} 条查询和 {pretty(data.documents)} 篇去重候选组成的伪检索集上，
          {data.models[data.models.length - 1].name} 相对基座{delta}。结果受候选池影响。</>} />
      <Results name="retrieval-scores" title="模型对比"
        fields={["模型", "三元组准确率", ...data.cuts.map((k) => "Recall@" + k), "MRR@" + cut, "NDCG@" + cut]}
        rows={data.models.map(({ name, scores, accuracy }) => [name, percent(accuracy),
          ...data.cuts.map((k) => percent(scores["Recall@" + k])),
          scores["MRR@" + cut].toFixed(4), scores["NDCG@" + cut].toFixed(4)])} />
    </>
  );
}

const measures = [["tps", "吞吐量"], ["first", "首字延迟"], ["p95", "P95 延迟"]] as const;
function seconds(n: number | null) { return n == null ? "—" : n.toFixed(2) + " s"; }

export function PerformanceReport({ data }: { data: typeof reports.performance }) {
  const [suite, setSuite] = useState(data.groups[0].key);
  const [metric, setMetric] = useState<typeof measures[number][0]>("tps");
  const { rows } = data.groups.find((group) => group.key === suite) ?? data.groups[0];
  const requests = rows.reduce((sum, x) => sum + x.requests, 0);
  const ok = rows.reduce((sum, x) => sum + x.ok, 0);
  const output = metric === "tps";
  return (
    <>
      {(data.failures > 0 || data.skipped.length > 0) && <p className="file-info" role="status">
        报告记录 {data.failures} 条失败信息。{data.skipped.length > 0 && "以下套件无样本，已跳过：" + data.skipped.join("、") + "。"}
      </p>}
      <Bars title={output ? "输出吞吐量" : metric === "first" ? "首个 Token · P50" : "端到端延迟 · P95"}
        control={<div className="actions">
          <select className="cutoff" aria-label="测试套件" value={suite} onChange={(e) => setSuite(e.target.value)}>
            {data.groups.map((group) => <option key={group.key} value={group.key}>{group.label}</option>)}
          </select>
          <Selector label="性能指标" options={measures} variant="segmented" value={metric} onChange={setMetric} />
        </div>}
        items={rows.map((row) => ({
          name: suite === "concurrency" ? "并发 " + row.concurrency :
            pretty(row.input) + (suite === "cases" ? " × " + row.concurrency : " tokens"),
          value: row[metric], label: output ? row.tps.toFixed(2) : seconds(row[metric]),
        }))}
        description={<>本组 {pretty(ok)} / {pretty(requests)} 个请求成功。
          {output ? "吞吐量按整组成功请求的输出 Token 数除以墙钟时间计算，单位为 tok/s。" : "延迟按成功请求统计，空值表示未采集。"}</>} />
      <Results name={"vllm-" + suite} title="推理记录"
        fields={["输入 Token", "并发", "成功 / 请求", "输出 tok/s", "TTFT P50", "延迟 P50", "延迟 P95"]}
        rows={rows.map((item) => [item.input, item.concurrency, item.ok + " / " + item.requests, item.tps.toFixed(2),
          seconds(item.first), seconds(item.p50), seconds(item.p95)])} />
    </>
  );
}

const logicGroups = [["difficulty", "按人数"], ["condition", "按条件"]] as const;
const conditions: Record<string, string> = {
  clean: "原题", flip_role: "身份互换", perturbed_leaf: "叶节点变更", perturbed_statement: "陈述变更",
  random_pair: "随机配对", reorder_statement: "调整语序", uncommon_name: "生僻人名",
};
function ratio(value: number, n: number) { return n ? percent(value / n) : "—"; }

export function LogicReport({ data }: { data: typeof reports.logic }) {
  const [group, setGroup] = useState<typeof logicGroups[number][0]>("difficulty");
  const overall = data.overall;
  const complete = overall.count - overall.failed - overall.truncated;
  return (
    <>
      <section className="panel summary-panel">
        <div className="section-heading">
          <h2>K&amp;K 逻辑推理</h2>
          <Selector label="样本分组" variant="segmented" options={logicGroups} value={group} onChange={setGroup} />
        </div>
        <dl className="values">
          <div><dt>整题准确率</dt><dd>{ratio(overall.correct, overall.count)}</dd></div>
          <div><dt>输出截断率</dt><dd>{ratio(overall.truncated, overall.count)}</dd></div>
          <div><dt>未截断准确率</dt><dd>{ratio(overall.completeCorrect, complete)}</dd></div>
          <div><dt>格式合规</dt><dd>{overall.valid} / {overall.count}</dd></div>
        </dl>
        <p className="hint">{overall.count} 道题中，{overall.truncated} 道因长度限制截断，{overall.failed} 道请求失败。
          成功且未截断的 {complete} 道题中答对了 {overall.completeCorrect} 道。这个子集不能代表全量难度。</p>
      </section>
      <Results name={"kk-" + group} title="分组结果" fields={[group === "difficulty" ? "题目人数" : "测试条件", "题数", "截断", "合规", "答对", "整题准确率"]}
        rows={data[group].map((row) => [
          group === "difficulty" ? row.name + " 人" : Object.prototype.hasOwnProperty.call(conditions, row.name) ? conditions[row.name] : row.name,
          row.count, row.truncated, row.valid, row.correct, ratio(row.correct, row.count),
        ])} />
    </>
  );
}

export function RouterReport({ data }: { data: typeof reports.router }) {
  return (
    <>
      <section className="panel summary-panel">
        <div className="section-heading"><h2>路由混淆矩阵</h2></div>
        <div className="matrices">
          {data.items.map(({ name, cells }) => (
            <div key={name}>
              <h3>{name}</h3>
              <table aria-label={name + "的混淆矩阵"}>
                <thead><tr><th>标注 / 预测</th><th>小模型</th><th>大模型</th></tr></thead>
                <tbody>{cells.map((row, i) => <tr key={i}>
                  <th>{i === 0 ? "小模型" : "大模型"}</th>
                  {row.map((n, j) => <td key={j} style={{ backgroundColor:
                    `rgba(68, 66, 226, ${(n / Math.max(1, row[0] + row[1])) * 0.28 + 0.03})` }}>{n}</td>)}
                </tr>)}</tbody>
              </table>
            </div>
          ))}
        </div>
        <p className="hint">{data.provisional && "样本使用暂定标签。"}误分率衡量需要大模型的请求被分给小模型的比例。
          {data.items.some((x) => x.small === 0) && "全部转给大模型也会得到零误分率，请结合分流比例与宏平均 F1 判断。"}</p>
      </section>
      <Results name="intent-routing" title="分流质量"
        fields={["模型", "样本", "宏平均 F1", "误分率", "小模型占比", "回退次数", "延迟 P95"]}
        rows={data.items.map((x) => [x.name, x.n, x.f1.toFixed(4), x.risk == null ? "—" : percent(x.risk), percent(x.small),
          x.fallback, x.p95 == null ? "—" : x.p95.toFixed(1) + " ms"])} />
    </>
  );
}
