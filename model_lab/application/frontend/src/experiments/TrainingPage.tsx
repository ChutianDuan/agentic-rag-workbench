import { Fragment, useState } from "react";
import { CaretRight, SlidersHorizontal, X } from "@phosphor-icons/react";
import { ExportCsv, ImportButton, Notice, Selector } from "../components/common/Controls";
import { PageTitle } from "../components/common/PageTitle";
import { TrainingChart } from "./TrainingChart";
import { TrainingConfig } from "./TrainingConfig";
import { intentSample, readIntent, readTraining, stages, type TrainingRun } from "./training";
import { percent, pretty } from "./read";

const tabs = [["retrieval", "检索微调"], ["intent", "意图路由"]] as const;
const fields = ["实验名称", "训练样本", "优化步数", "末次损失", "最佳准确率", "状态"];

function status(run: TrainingRun) {
  if (!run.maxSteps) return "已记录";
  return run.steps >= run.maxSteps ? "已完成" : "检查点";
}

function TrainingRecords({ runs }: { runs: TrainingRun[] }) {
  const [detail, setDetail] = useState<string | null>(null);
  return (
    <section className="records">
      <div className="section-heading">
        <h2>实验记录 <small>{runs.length}</small></h2>
        <ExportCsv name="retrieval-training" rows={[fields, ...runs.map((run) =>
          [run.name, run.samples, run.steps, run.last.value, run.best && percent(run.best.value), status(run)])]} />
      </div>
      <div className="table-wrap">
        <table className="training-table">
          <thead><tr>{fields.map((key) => <th key={key}>{key}</th>)}<th aria-label="详情" /></tr></thead>
          <tbody>
            {runs.map((run, i) => {
              const expanded = detail === run.source;
              const config = run.config;
              const toggle = () => setDetail(expanded ? null : run.source);
              return (
                <Fragment key={run.source}>
                  <tr className="interactive-row" onClick={toggle}>
                    <td><button type="button" className="experiment-name" aria-expanded={expanded}>
                      <i className={"swatch swatch-" + i} />{run.name}
                    </button></td>
                    <td>{run.samples ? pretty(run.samples) : "—"}</td><td>{pretty(run.steps)}</td>
                    <td>{run.last.value.toFixed(4)}</td>
                    <td>{run.best ? percent(run.best.value) : "—"}</td>
                    <td><span className="with-dot"><i className={status(run) === "已完成" ? "dot ok" : "dot"} />{status(run)}</span></td>
                    <td><CaretRight className={expanded ? "rotate" : ""} /></td>
                  </tr>
                  {expanded && <tr className="detail-row"><td colSpan={7}>
                    <dl className="values">
                      <div className="phone-value"><dt>训练样本</dt><dd>{run.samples ? pretty(run.samples) : "—"}</dd></div>
                      <div className="phone-value"><dt>优化步数</dt><dd>{pretty(run.steps)}</dd></div>
                      <div className="phone-value"><dt>状态</dt><dd>{status(run)}</dd></div>
                      <div><dt>末次日志步数</dt><dd>{pretty(run.last.step)}</dd></div>
                      <div><dt>最佳验证步数</dt><dd>{run.best ? pretty(run.best.step) : "—"}</dd></div>
                      {config && <>
                        <div><dt>LoRA 秩 / α</dt><dd>{config.lora_r} / {config.lora_alpha}</dd></div>
                        <div><dt>初始学习率</dt><dd>{config.learning_rate}</dd></div>
                        <div><dt>训练轮数</dt><dd>{config.num_epochs}</dd></div>
                        <div><dt>三元组间隔</dt><dd>{config.triplet_margin}</dd></div>
                        <div><dt>每卡批量</dt><dd>{config.per_device_train_batch_size}</dd></div>
                        <div><dt>梯度累积</dt><dd>{config.grad_acc_steps}</dd></div>
                      </>}
                    </dl>
                    <p className="hint">日志来源 <code>{config ? `${run.source}/checkpoint-${run.steps}/trainer_state.json` : run.source}</code></p>
                  </td></tr>}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function IntentRecord({ run }: { run: typeof intentSample }) {
  const rows = [
    ["基座模型", run.base], ["训练类型", run.smoke ? "两步检查" : "正式训练"], ["随机种子", run.seed],
    ["训练轮数", run.epoch], ["训练用时", run.duration.toFixed(2) + " 秒"], ["平均损失", run.loss.toFixed(5)],
    ["适配器权重更新", run.verified == null ? "无记录" : run.verified ? "已验证" : "未通过"],
  ] as const;
  return (
    <section className="panel summary-panel">
      <div className="section-heading">
        <h2>LoRA 训练结果</h2>
        <ExportCsv name="intent-training" rows={[rows.map(([key]) => key), rows.map(([, value]) => value)]} />
      </div>
      <dl className="values">{rows.map(([key, value]) => <div key={key}><dt>{key}</dt><dd>{value}</dd></div>)}</dl>
      <p className="hint">{run.smoke ? "本次只验证训练链路和参数更新。路由效果需要用独立标注集评估。" : "请对照同一批样本的底座与适配器评估结果，核查大模型请求的误分率。"}</p>
      <a href="#evaluation" className="text-link">查看测试评估 <CaretRight /></a>
    </section>
  );
}

export function TrainingPage({ active }: { active: boolean }) {
  const [tab, setTab] = useState<typeof tabs[number][0]>("retrieval");
  const [configure, setConfigure] = useState(false);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [imported, setImported] = useState<TrainingRun>();
  const [intentRun, setIntentRun] = useState<{ name: string; data: typeof intentSample }>();
  if (!active) return null;
  const intent = tab === "intent";
  const file = intent ? intentRun?.name : imported?.source;
  const runs = imported ? [...stages, imported] : stages;
  const subtitle = intent
    ? (intentRun?.data.base || "Qwen2.5-0.5B-Instruct") + "  /  LoRA"
    : imported ? "与历史检索实验对比" : "KaLM-Embedding-0.5B  /  DuReader Retrieval";

  function read(data: unknown, name: string) {
    if (intent) setIntentRun({ name, data: readIntent(data) });
    else setImported({ ...readTraining(data), name: "导入 · " + name.replace(/\.json$/i, ""), source: name });
    setRevision((value) => value + 1);
    setError("");
  }
  return (
    <>
      <PageTitle title="模型微调" description={subtitle + (file ? "  ·  本地导入" : "  ·  历史实验")} action={
        <>
          <ImportButton label="导入日志" onRead={read} onError={setError} />
          <button className="button-primary" onClick={() => setConfigure(true)}><SlidersHorizontal />配置训练</button>
        </>
      } />
      <Selector label="训练任务" options={tabs} value={tab} onChange={(value) => { setError(""); setTab(value); }} />
      {error && <Notice onClose={() => setError("")}>{error}</Notice>}
      {file && <div className="file-info"><span className="truncate">{file} · 仅在当前页面内存中读取</span>
        <button className="button-quiet" onClick={() => intent ? setIntentRun(undefined) : setImported(undefined)}><X />移除导入</button>
      </div>}
      {intent ? <IntentRecord run={intentRun?.data || intentSample} /> :
        <Fragment key={file ? revision : "history"}><TrainingChart runs={runs} /><TrainingRecords runs={runs} /></Fragment>}
      {configure && <TrainingConfig intent={intent} onClose={() => setConfigure(false)} />}
    </>
  );
}
