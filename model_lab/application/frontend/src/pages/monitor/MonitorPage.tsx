import { useCallback, useEffect, useState } from "react";
import { buildMetricPoint } from "../../app/appState";
import { Notice } from "../../components/common/Controls";
import { PageTitle } from "../../components/common/PageTitle";
import { RefreshButton } from "../../components/common/RefreshButton";
import { MetricsChartPanel } from "../../components/monitor/MetricsChartPanel";
import { ServiceHealthPanel } from "../../components/monitor/ServiceHealthPanel";
import { useResource } from "../../hooks/useResource";
import type { Gateway } from "../../services/apiClient";
import { getMonitorOverview } from "../../services/monitorService";
import type { HealthSnapshot } from "../../types/api";
import type { LatencyDistribution, MetricPoint, MonitorOverview } from "../../types/monitor";
import { formatBytesGb, formatCurrencyUsd, formatDateTime, formatDurationMs, formatNumber, formatPercent, formatRatio } from "../../utils/format";

function Summary({ values }: { values: [string, string][] }) {
  return (
    <dl className="values monitor-values">
      {values.map(([title, value]) => <div key={title}><dt>{title}</dt><dd>{value}</dd></div>)}
    </dl>
  );
}

function Performance({ data }: { data: MonitorOverview }) {
  const { experience, quality, ingest, cost, throughput, rag, queue } = data;
  const rows: [string, LatencyDistribution][] = [
    ["首字延迟", experience.ttft_ms], ["完整回答", experience.e2e_latency_ms],
    ["检索总耗时", quality.retrieval_ms], ["LanceDB 查询", quality.lancedb_ms],
    ["文档解析", ingest.document_parse_ms], ["入库至可检索", experience.ingest_ready_ms],
  ];
  return (
    <>
      <section className="monitor-distribution">
        <div className="section-heading">
          <h2>请求表现</h2>
          <span className="hint">近 {experience.window_seconds} 秒 · 问答 {experience.chat_samples} 次 · 入库 {experience.ingest_samples} 次</span>
        </div>
        <div className="table-wrap data-table" role="region" aria-label="请求耗时分布" tabIndex={0}>
          <table>
            <thead><tr><th>耗时指标</th><th>最近</th><th>平均值</th><th>P50</th><th>P95</th><th>P99</th></tr></thead>
            <tbody>{rows.map(([name, dist]) => <tr key={name}><td>{name}</td>
              {(["last", "avg", "p50", "p95", "p99"] as const).map((key) => <td key={key}>{formatDurationMs(dist?.[key])}</td>)}
            </tr>)}</tbody>
          </table>
        </div>
        <p className="table-note scroll-note">左右滑动查看各延迟分位数</p>
      </section>
      <section className="panel panel-stack">
        <div className="section-heading"><h2>队列与知识库</h2><a className="text-link" href="#tasks">任务队列</a></div>
        <Summary values={[
          ["等待 / 运行 / 失败", [queue.pending, queue.running, queue.failed].join(" / ")],
          ["Worker 实例", formatNumber(queue.worker_count)],
          ["Worker 并发", formatNumber(queue.worker_concurrency_observed)],
          ["活跃 SSE", formatNumber(throughput.active_sse_connections)],
          ["就绪文档", formatNumber(rag.documents_ready)], ["文档片段", formatNumber(rag.total_chunks)],
          ["平均片段数", formatNumber(ingest.chunk_count.avg)], ["平均引用数", formatNumber(quality.citation_count_avg)],
        ]} />
      </section>
      <section className="panel panel-stack">
        <h2>质量与用量</h2>
        <Summary values={[
          ["错误率", formatRatio(quality.error_rate)], ["超时率", formatRatio(quality.timeout_rate)],
          ["无上下文比例", formatRatio(quality.no_context_ratio)], ["问答总成本", formatCurrencyUsd(cost.chat_cost_total_usd)],
          ["输入 Token", formatNumber(cost.prompt_tokens_total)], ["输出 Token", formatNumber(cost.completion_tokens_total)],
          ["每请求成本", formatCurrencyUsd(cost.cost_per_request_usd)], ["入库总成本", formatCurrencyUsd(cost.ingest_cost_total_usd)],
        ]} />
        <p className="hint">成本根据服务配置的单价估算。缺少样本时不显示分位数，未配置单价时金额可能为零。</p>
      </section>
    </>
  );
}

export function MonitorPage({ gateway, health }: { gateway: Gateway; health: HealthSnapshot | null }) {
  const [points, setPoints] = useState<MetricPoint[]>([]);
  const { data, loading, error, refresh } = useResource(useCallback(() => getMonitorOverview(gateway), [gateway]), 5000);
  useEffect(() => {
    if (data) setPoints((current) => [...current.slice(-59), buildMetricPoint(data)]);
  }, [data]);

  return (
    <>
      <PageTitle title="服务监控" description={data ? "全局快照 · " + formatDateTime(data.updated_at) + " 更新" : "网关依赖、资源占用与请求表现"}
        action={<RefreshButton loading={loading} refresh={refresh} />} />
      {error && <Notice>{error} {data ? "已保留最近一次成功快照。" : "仅显示网关健康检查结果。"}</Notice>}
      <div className="panel-stack">
        {data && <section className="panel">
          <Summary values={[
            ["CPU 使用率", formatPercent(data.system.cpu_percent)], ["主机内存", formatBytesGb(data.system.memory_used_gb, data.system.memory_total_gb)],
            ["磁盘使用率", formatPercent(data.system.disk_percent)], ["请求 / 秒", formatNumber(data.throughput.qps)],
          ]} />
        </section>}
        <div className={data ? "monitor-main" : ""}>
          {data && <MetricsChartPanel points={points} />}
          <ServiceHealthPanel services={data?.services} health={health} />
        </div>
        {data && <section className="panel">
          <div className="section-heading"><h2>GPU 资源</h2><span className="hint">设备编号按服务端采集范围显示</span></div>
          {data.gpu.length ? data.gpu.map((card) => (
            <div className="gpu-line" key={card.id}>
              <span><strong>GPU {card.id}</strong><small>{card.name}</small></span>
              <div>计算 {formatPercent(card.util_percent)}<progress max="100" value={card.util_percent ?? undefined} /></div>
              <div>显存 {formatBytesGb(card.memory_used_mb == null ? null : card.memory_used_mb / 1024,
                card.memory_total_mb == null ? null : card.memory_total_mb / 1024)}
                <progress max={card.memory_total_mb ?? 1} value={card.memory_used_mb ?? undefined} /></div>
              <span>{card.temperature == null ? "—" : card.temperature + " °C"}</span>
            </div>
          )) : <p className="hint">未采集到 GPU 指标。</p>}
        </section>}
        {data && <Performance data={data} />}
      </div>
    </>
  );
}
