import { useState } from "react";
import type { MetricPoint } from "../../types/monitor";
import { Selector } from "../common/Controls";

const choices = [["cpu", "CPU"], ["gpu", "GPU"], ["throughput", "QPS"], ["api_ms", "采集耗时"]] as const;
type Metric = typeof choices[number][0];

export function MetricsChartPanel({ points }: { points: MetricPoint[] }) {
  const [metric, setMetric] = useState<Metric>("cpu");
  const [focus, setFocus] = useState<number>();
  const samples = points.map((point) => point[metric]);
  const unit = metric === "throughput" ? " req/s" : metric === "api_ms" ? " ms" : "%";
  const max = unit === "%" ? 100 : Math.max(...samples.map((item) => item ?? 0), 1);
  const index = focus === undefined ? points.length - 1 : Math.min(focus, points.length - 1);
  const current = samples[index];
  const x = (i: number) => 8 + i * 684 / Math.max(points.length - 1, 1);
  const y = (value: number) => 8 + (1 - value / max) * 134;
  // 缺失样本断开连线，不将暂不可用的指标补零。
  const path = samples.map((value, i) => value == null ? "" :
    `${samples[i - 1] == null ? "M" : "L"}${x(i)},${y(value)}`).join(" ");
  const caption = choices.find(([key]) => key === metric)![1];
  return (
    <section className="panel monitor-trend">
      <div className="section-heading"><h2>资源趋势</h2>
        <Selector label="趋势指标" options={choices} variant="segmented" value={metric} onChange={setMetric} />
      </div>
      <div className="trend-readout">
        <strong>{current == null ? "—" : Number(current.toFixed(3)) + unit}</strong>
        <span>{points[index]?.label}</span>
        <span>{metric === "gpu" ? "可见 GPU 平均值" : caption} · {points.length} 次采样</span>
      </div>
      {path.trim() ? <>
        <svg viewBox="0 0 700 150" preserveAspectRatio="none" className="trend-svg" role="img" tabIndex={0}
          aria-label={caption + " 最近采样趋势，可用方向键查看采样值"}
          onBlur={() => setFocus(undefined)}
          onKeyDown={(event) => {
            if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
            event.preventDefault();
            setFocus(Math.max(0, Math.min(points.length - 1, index + (event.key === "ArrowLeft" ? -1 : 1))));
          }}
          onPointerLeave={() => setFocus(undefined)}
          onPointerMove={(event) => {
            const box = event.currentTarget.getBoundingClientRect();
            const ratio = ((event.clientX - box.left) / box.width * 700 - 8) / 684;
            setFocus(Math.round(Math.max(0, Math.min(1, ratio)) * (points.length - 1)));
          }}>
          {[0, .25, .5, .75, 1].map((ratio) => <line key={ratio} x1="0" x2="700" y1={y(ratio * max)} y2={y(ratio * max)} stroke="var(--line)" strokeDasharray="4 4" />)}
          <path d={path} fill="none" stroke="var(--series)" strokeWidth="2.5" vectorEffect="non-scaling-stroke" />
          {current != null && <>
            <line x1={x(index)} x2={x(index)} y1={8} y2={142} stroke="var(--subtle)" />
            <circle cx={x(index)} cy={y(current)} r="5" fill="var(--series)" stroke="white" strokeWidth="2" />
          </>}
        </svg>
        <div className="trend-axis"><span>{points[0]?.label}</span><span>0 – {max}{unit}</span><span>{points[points.length - 1]?.label}</span></div>
      </> : <div className="chart-empty">当前没有可用样本</div>}
    </section>
  );
}
