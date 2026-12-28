import { useState } from "react";
import type { AgentStepEvent, AgentToolCallEvent, AgentToolResultEvent,
  StreamResumeEvent, StreamTransportEvent } from "../services/chatService";
import type { Citation } from "../types/citation";
import type { AgentTraceRow, RetrievalTraceDetails, TraceCitation } from "../components/AgentTracePanel";


function summarizeValue(value: unknown, maxLength = 140): string {
  if (value === null || value === undefined) {
    return "";
  }
  const text = typeof value === "string" ? value : JSON.stringify(value);
  if (!text) {
    return "";
  }
  return text.length > maxLength ? `${text.slice(0, maxLength)}...` : text;
}

function asNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === "string" && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function getRetrievalTrace(result: unknown): RetrievalTraceDetails | undefined {
  const data = unwrapToolResult(result);
  if (!data) {
    return undefined;
  }
  const retrieval = data.retrieval;
  if (!retrieval || typeof retrieval !== "object") {
    return undefined;
  }
  const item = retrieval as Record<string, unknown>;
  return {
    provider: typeof item.provider === "string" ? item.provider : undefined,
    denseTopK: asNumber(item.dense_top_k),
    rerankTopK: asNumber(item.rerank_top_k),
    candidateCount: asNumber(item.candidate_count),
    mysqlHydratedCount: asNumber(item.mysql_hydrated_candidate_count),
    vectorSearchLatencyMs: asNumber(item.vector_search_latency_ms),
    rerankLatencyMs: asNumber(item.rerank_latency_ms),
    retrievalLatencyMs: asNumber(item.retrieval_latency_ms),
    rerankModel: typeof item.rerank_model === "string" ? item.rerank_model : undefined,
    rerankProvider: typeof item.rerank_provider === "string" ? item.rerank_provider : undefined,
    rerankUsed: typeof item.rerank_used === "boolean" ? item.rerank_used : null,
  };
}

function unwrapToolResult(result: unknown): Record<string, unknown> | null {
  if (!result || typeof result !== "object") return null;
  const outer = result as Record<string, unknown>;
  return outer.data && typeof outer.data === "object"
    ? outer.data as Record<string, unknown>
    : null;
}

function normalizeCitation(value: unknown): Citation | null {
  if (!value || typeof value !== "object") {
    return null;
  }
  const item = value as Record<string, unknown>;
  const docId = asNumber(item.doc_id);
  const chunkId = asNumber(item.chunk_id);
  const chunkIndex = asNumber(item.chunk_index);
  if (docId === null || chunkId === null || chunkIndex === null) {
    return null;
  }
  return {
    citation_id: asNumber(item.citation_id) ?? undefined,
    doc_id: docId,
    chunk_id: chunkId,
    chunk_index: chunkIndex,
    score: asNumber(item.score) ?? 0,
    snippet: String(item.snippet ?? ""),
    created_at: typeof item.created_at === "string" ? item.created_at : undefined,
  };
}

export function normalizeCitations(value: unknown): Citation[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return value.map(normalizeCitation).filter((item): item is Citation => item !== null);
}

function getResultCitations(result: unknown): TraceCitation[] {
  const data = unwrapToolResult(result);
  if (!data) {
    return [];
  }
  const results = data.results;
  if (!Array.isArray(results)) {
    return [];
  }
  return results.map((value) => {
    const item = value && typeof value === "object" ? value as Record<string, unknown> : {};
    return {
      docId: asNumber(item.doc_id),
      chunkId: asNumber(item.chunk_id),
      chunkIndex: asNumber(item.chunk_index),
      score: asNumber(item.score),
      snippet: String(item.snippet ?? ""),
      title: typeof item.title === "string" ? item.title : undefined,
      originalRank: asNumber(item.original_rank),
      lancedbRank: asNumber(item.lancedb_rank),
      lancedbScore: asNumber(item.lancedb_score),
      rerankScore: asNumber(item.rerank_score),
    };
  });
}

function getResultCount(result: unknown): number | null {
  const data = unwrapToolResult(result);
  if (!data) {
    return null;
  }
  if (typeof data.total === "number") {
    return data.total as number;
  }
  if (Array.isArray(data.results)) {
    return data.results.length;
  }
  return null;
}

function getResultError(result: unknown): string | null {
  if (!result || typeof result !== "object") {
    return null;
  }
  const error = (result as { error?: unknown }).error;
  return typeof error === "string" && error.trim() ? error.trim() : null;
}

export function useAgentTrace() {
  const [agentTraceRows, setAgentTraceRows] = useState<AgentTraceRow[]>([]);

  function upsert(row: AgentTraceRow) {
    setAgentTraceRows((current) => {
      const index = current.findIndex((item) => item.id === row.id);
      if (index < 0) return [...current, row];
      return current.map((item, i) => index === i ? { ...item, ...row } : item);
    });
  }

  // 步骤和工具都可能出现多次，用服务端行 ID 合并开始和结束事件。
  function handleAgentStepEvent(event: AgentStepEvent) {
    const forced = event.step_type === "forced_tool_call";
    const running = event.status === "RUNNING";
    const called = event.decision === "tool_call";
    const output = forced ? "根据问题检索知识库" : running ? "等待模型响应" :
      called ? `调用 ${event.tool_call_count} 个工具` : "答案已生成";
    upsert({
      id: "step-" + event.step_id,
      type: event.type,
      title: forced ? "检索路由" : called ? "选择工具" : running ? "模型决策" : "生成答案",
      runId: event.run_id,
      eventId: String(event.event_id),
      status: event.status ?? "RUNNING",
      latencyMs: event.latency_ms,
      output,
    });
  }

  function toolRow(event: AgentToolCallEvent | AgentToolResultEvent) {
    return {
      id: "tool-" + event.tool_call_row_id,
      type: event.type,
      title: event.tool_name ?? "工具调用",
      input: summarizeValue(event.arguments, 500),
      runId: event.run_id,
      eventId: String(event.event_id),
      status: event.status ?? "RUNNING",
      latencyMs: event.latency_ms,
    };
  }

  function handleAgentToolCallEvent(event: AgentToolCallEvent) {
    upsert({ ...toolRow(event), output: "执行中" });
  }

  function handleAgentToolResultEvent(event: AgentToolResultEvent) {
    const count = getResultCount(event.result);
    const error = event.error_message || getResultError(event.result);
    upsert({
      ...toolRow(event),
      output: error || (count == null ? "已获得工具结果" : `获得 ${count} 条结果`),
      retrieval: getRetrievalTrace(event.result),
      citations: getResultCitations(event.result),
    });
  }

  function handleStreamTransportEvent({ type, payload, eventId }: StreamTransportEvent) {
    const row = { id: type, type, eventId, status: "SUCCESS" };
    if (type === "delta") {
      setAgentTraceRows((rows) => rows.some((item) => item.type === "delta") ? rows :
        [...rows, { ...row, status: "RUNNING", title: "接收正文" }]);
      return;
    }
    if (!["done", "error", "final"].includes(type)) return;
    setAgentTraceRows((rows) => rows.map((item) => {
      if (item.status !== "RUNNING") return item;
      if (type === "error") return { ...item, status: "ERROR" };
      return item.type === "delta" ? { ...item, status: "SUCCESS" } : item;
    }));
    if (type === "error") {
      upsert({ ...row, title: "传输中断", status: "ERROR", output: String(payload.message) });
    } else if (type === "final") {
      upsert({ ...row, title: "保存答案与引用" });
    } else {
      const meta = payload.meta as Record<string, unknown> | undefined;
      upsert({
        ...row, title: "传输完成",
        latencyMs: asNumber(meta?.e2e_latency_ms) ?? undefined,
        output: "端到端耗时 · 事件 " + eventId,
      });
    }
  }

  function handleStreamResume(event: StreamResumeEvent) {
    upsert({
      id: "resume-" + event.attempt, type: "resume", status: "SUCCESS",
      title: "连接已恢复", output: `从事件 ${event.lastEventId} 继续接收`,
    });
  }

  return {
    agentTraceRows, setAgentTraceRows, handleAgentStepEvent, handleAgentToolCallEvent,
    handleAgentToolResultEvent, handleStreamResume, handleStreamTransportEvent,
  };
}
