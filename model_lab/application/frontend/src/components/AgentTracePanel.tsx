import { ArrowCounterClockwise, Check, CircleNotch, WarningCircle } from "@phosphor-icons/react";
import { formatDurationMs, formatScore } from "../utils/format";

export interface TraceCitation {
  docId?: number | null;
  chunkId?: number | null;
  chunkIndex?: number | null;
  score?: number | null;
  snippet?: string;
  title?: string;
  originalRank?: number | null;
  lancedbRank?: number | null;
  lancedbScore?: number | null;
  rerankScore?: number | null;
}

export interface RetrievalTraceDetails {
  provider?: string;
  denseTopK?: number | null;
  rerankTopK?: number | null;
  candidateCount?: number | null;
  mysqlHydratedCount?: number | null;
  vectorSearchLatencyMs?: number | null;
  rerankLatencyMs?: number | null;
  retrievalLatencyMs?: number | null;
  rerankModel?: string;
  rerankProvider?: string;
  rerankUsed?: boolean | null;
}

export interface AgentTraceRow {
  id: string;
  title: string;
  type: string;
  input?: string;
  output?: string;
  latencyMs?: number;
  status: string;
  retrieval?: RetrievalTraceDetails;
  citations?: TraceCitation[];
  runId?: number | null;
  eventId?: string | null;
}

export function AgentTracePanel({ rows }: { rows: AgentTraceRow[] }) {
  const run = rows.find((row) => row.runId)?.runId;
  return (
    <div className="trace">
      {run && <p className="hint">运行 #{run} · {rows.length} 个步骤</p>}
      <ol>{rows.map((row) => {
        const failed = ["FAILED", "FAILURE", "ERROR"].includes(row.status);
        const Icon = failed ? WarningCircle : row.status === "RUNNING" ? CircleNotch :
          row.type === "resume" ? ArrowCounterClockwise : Check;
        const retrieval = row.retrieval;
        return (
          <li key={row.id}>
            <i className={failed ? "failed" : row.status === "RUNNING" ? "running" : ""}>
              <Icon size={14} weight="bold" className={row.status === "RUNNING" ? "spin" : ""} />
            </i>
            <div>
              <h3>{row.title}<small>{row.latencyMs != null ? formatDurationMs(row.latencyMs) : row.eventId ? "id " + row.eventId : ""}</small></h3>
              {row.output && <p>{row.output}</p>}
              {row.input && <details><summary>输入参数</summary><p>{row.input}</p></details>}
              {retrieval && (
                <details>
                  <summary>{retrieval.provider} · 检索详情</summary>
                  <p>候选 {retrieval.candidateCount ?? "—"} · 回表 {retrieval.mysqlHydratedCount ?? "—"}</p>
                  <p>向量查询 {formatDurationMs(retrieval.vectorSearchLatencyMs)} · 重排 {formatDurationMs(retrieval.rerankLatencyMs)}</p>
                  {retrieval.rerankUsed && <p>{retrieval.rerankModel}</p>}
                </details>
              )}
              {!!row.citations?.length && <details>
                <summary>查看 {row.citations.length} 个命中片段</summary>
                {row.citations.map((hit, i) => <blockquote key={i}>
                  {hit.title ?? "文档 #" + hit.docId} · 得分 {formatScore(hit.score ?? NaN)}
                  <p>{hit.snippet}</p>
                </blockquote>)}
              </details>}
            </div>
          </li>
        );
      })}</ol>
    </div>
  );
}
