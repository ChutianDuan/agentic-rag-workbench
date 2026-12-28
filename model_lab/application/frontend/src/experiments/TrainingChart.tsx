import { useEffect, useId, useRef, useState } from "react";
import { Selector } from "../components/common/Controls";
import { metrics, trainingTick, type Point, type TrainingMetric, type TrainingRun } from "./training";
import { percent, pretty } from "./read";

const colors = ["var(--teal)", "var(--series)", "var(--orange)"];

function closest(points: Point[], step: number) {
  let low = 0;
  let high = points.length - 1;
  while (low < high) {
    const mid = Math.floor((low + high) / 2);
    if (points[mid].step < step) low = mid + 1;
    else high = mid;
  }
  const prev = points[low - 1];
  return prev && step - prev.step < points[low].step - step ? prev : points[low];
}

function display(value: number, metric: TrainingMetric) {
  if (metric === "accuracy") return percent(value);
  if (value && (metric === "rate" || value < 0.0001)) return value.toExponential(3);
  return value.toFixed(4);
}

function niceStep(value: number) {
  const power = Math.max(Number.MIN_VALUE, 10 ** Math.floor(Math.log10(value || 1)));
  const multiple = [1, 2, 2.5, 5, 10].find((n) => n >= value / power - 1e-12);
  return (multiple ?? 10) * power;
}

export function TrainingChart({ runs }: { runs: TrainingRun[] }) {
  const [metric, setMetric] = useState<TrainingMetric>("loss");
  const [hidden, setHidden] = useState<string[]>([]);
  const [probe, setProbe] = useState<number | null>(null);
  const id = useId();
  const host = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState({ width: 1000, height: 310 });
  useEffect(() => {
    const observer = new ResizeObserver(([{ contentRect }]) => {
      if (contentRect.width > 0) setSize({ width: Math.round(contentRect.width), height: Math.round(contentRect.height) });
    });
    observer.observe(host.current!);
    return () => observer.disconnect();
  }, []);

  const all = runs.map((run, i) => ({
    points: run.series[metric], name: run.config ? "阶段 " + (i + 1) : "导入日志", key: run.source, color: colors[i],
  })).filter((line) => line.points.length);
  const active = all.filter((line) => !hidden.includes(line.key));
  const lines = active.length ? active : all;
  const { width: w, height: h } = size;
  const narrow = w < 540;
  const right = w - 21;
  const top = 17;
  const bottom = h - 39;
  let low = 1;
  let high = 0;
  let steps = 1;
  for (const { points } of lines) {
    for (const p of points) {
      low = Math.min(low, p.value);
      high = Math.max(high, p.value);
      steps = Math.max(steps, p.step);
    }
  }

  const start = metric === "accuracy" ? Math.max(0, low - 0.001) : 0;
  const dy = niceStep((high - start || 1) / (narrow ? 6 : 9));
  const min = Math.floor(start / dy) * dy;
  const intervals = Math.max(1, Math.ceil((high - min) / dy - 1e-8));
  const labels = Array.from({ length: intervals + 1 }, (_, i) => trainingTick(min + i * dy, metric));
  const left = Math.max(47, ...labels.map((text) => 12 + text.length * 9));
  const dx = Math.ceil(niceStep(steps / (narrow ? 5 : 10)));
  const ticks = Math.ceil(steps / dx);
  const x = (step: number) => left + step / (ticks * dx) * (right - left);
  const y = (value: number) => bottom - (value - min) / (dy * intervals) * (bottom - top);
  const pick = (step: number) => setProbe(Math.max(0, Math.min(steps, step)));
  const selected = probe === null ? [] : lines.flatMap((line) => {
    const last = line.points[line.points.length - 1];
    return probe > last.step + dx * 0.15 ? [] : [{ ...line, point: closest(line.points, probe) }];
  });
  const pointer = selected.length ? x(selected[0].point.step) : left;
  const label = metrics.find(([key]) => key === metric)![1];

  return (
    <section className="panel training-chart">
      <div className="chart-header">
        <h2>训练曲线</h2>
        <div className="chart-legend">
          {all.map((line) => {
            const enabled = lines.includes(line);
            return (
              <button type="button" key={line.name} aria-pressed={enabled} disabled={enabled && lines.length === 1}
                onClick={() => {
                  setProbe(null);
                  setHidden(enabled ? [...hidden, line.key] : hidden.filter((key) => key !== line.key));
                }}>
                <span style={{ background: line.color }} />{line.name}
              </button>
            );
          })}
        </div>
        <Selector label="训练指标" options={metrics} value={metric} variant="segmented"
          onChange={(value) => { setProbe(null); setMetric(value); setHidden([]); }} />
      </div>
      <div className="plot" ref={host}>
        {!lines.length ? <p className="chart-empty">当前日志没有{label}记录</p> : (
          <svg viewBox={`0 0 ${w} ${h}`} width="100%" height="100%" tabIndex={0}
            role="img" aria-label={label + "随优化步数变化，可用方向键查看采样值"}
            onPointerMove={(e) => pick((e.clientX - e.currentTarget.getBoundingClientRect().left - left) * ticks * dx / (right - left))}
            onPointerLeave={() => setProbe(null)} onBlur={() => setProbe(null)}
            onKeyDown={(e) => {
              if (e.key === "Escape") setProbe(null);
              if (["Home", "End", "ArrowRight", "ArrowLeft"].includes(e.key)) {
                e.preventDefault();
                const samples = lines.flatMap(({ points }) => points.map((p) => p.step)).sort((a, b) => a - b);
                const first = samples[0], last = samples[samples.length - 1];
                if (e.key === "Home") pick(first);
                if (e.key === "End") pick(last);
                if (e.key === "ArrowRight") pick(samples.find((s) => probe === null || s > probe) ?? last);
                if (e.key === "ArrowLeft") pick(samples.reverse().find((s) => probe === null || s < probe) ?? first);
              }
            }}>
            {labels.map((text, i) => {
              const value = min + i * dy;
              return (
                <g key={i}>
                  <line x1={left} x2={right} y1={y(value)} y2={y(value)} className={i ? "gridline" : "axis"} />
                  <text x={left - 10} y={y(value) + 5} textAnchor="end">{text}</text>
                </g>
              );
            })}
            <line x1={left} x2={left} y1={top} y2={bottom} className="axis" />
            {Array.from({ length: ticks + 1 }, (_, i) => (
              <g key={i}>
                <line x1={x(i * dx)} x2={x(i * dx)} y1={bottom} y2={bottom + 6} className="axis" />
                <text x={x(i * dx)} y={bottom + 25} textAnchor="middle">
                  {i * dx >= 1000 ? (i * dx / 1000) + "k" : i * dx}
                </text>
              </g>
            ))}
            {lines.map(({ name, color, points }, i) => {
              const path = points.map((p, j) => (j ? "L" : "M") + x(p.step).toFixed(2) + "," + y(p.value).toFixed(2)).join("");
              const last = points[points.length - 1];
              const fillId = id + "-shade-" + i;
              return (
                <g key={name}>
                  <defs>
                    <linearGradient id={fillId} x1="0" x2="0" y1="0" y2="1">
                      <stop offset="0%" stopColor={color} stopOpacity=".16" />
                      <stop offset="100%" stopColor={color} stopOpacity=".018" />
                    </linearGradient>
                  </defs>
                  <path fill={"url(#" + fillId + ")"} d={path + `L${x(last.step)},${bottom} H${x(points[0].step)} Z`} />
                  <path fill="none" d={path} stroke={color} strokeWidth={narrow ? 1.8 : 2.5} strokeLinejoin="round" strokeLinecap="round" />
                  <circle cx={x(last.step)} cy={y(last.value)} fill={color} r={4.6} stroke="white" />
                </g>
              );
            })}
            {selected.length > 0 && <line className="cursor-line" x1={pointer} x2={pointer} y1={top} y2={bottom} />}
            {selected.map(({ name, point, color }) => (
              <circle key={name} cx={x(point.step)} cy={y(point.value)} fill={color} r={5} stroke="white" strokeWidth={2} />
            ))}
          </svg>
        )}
        {selected.length > 0 && (
          <div className="plot-tip" role="status" style={{ left: Math.max(2, Math.min(w - 225, pointer + (pointer > w / 2 ? -236 : 15))) }}>
            {selected.map(({ name, point, color }) => (
              <div key={name}><i style={{ background: color }} />{name} · {pretty(point.step)} 步 <b>{display(point.value, metric)}</b></div>
            ))}
          </div>
        )}
      </div>
      <p className="axis-title">优化步数（step）</p>
    </section>
  );
}
