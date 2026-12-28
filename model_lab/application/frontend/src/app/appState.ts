import type { DocumentListItem } from "../types/document";
import type { ChatMessage } from "../types/message";
import type { MetricPoint, MonitorOverview } from "../types/monitor";
import { nowIso } from "../utils/format";

export const modes = [
  ["agent", "Agent"],
  ["rag", "检索问答"],
  ["async", "异步任务"],
] as const;
export type ChatMode = typeof modes[number][0];
export interface Preferences {
  mode: ChatMode;
  topK: number;
}

export function describeError(error: unknown) {
  if (error instanceof TypeError && error.message === "Failed to fetch") return "无法连接网关，请确认服务地址和网络状态。";
  return error instanceof Error ? error.message : "请求未完成，请稍后重试。";
}

export function documentState(document: DocumentListItem) {
  if (document.index_status === "indexed") return "ready";
  if (document.index_status === "failed" || document.status === "failed") return "failed";
  return "processing";
}

export function buildLocalMessage(sessionId: number, role: ChatMessage["role"], content: string): ChatMessage {
  const timestamp = nowIso();
  return {
    message_id: -(Date.now() * 2 + Number(role === "assistant")),
    session_id: sessionId, role, content, status: role === "assistant" ? "PROCESSING" : "SUCCESS",
    citations: [], created_at: timestamp, updated_at: timestamp,
  };
}

export function buildMetricPoint(snapshot: MonitorOverview): MetricPoint {
  const gpu = snapshot.gpu.flatMap((device) => device.util_percent == null ? [] : [device.util_percent]);
  return {
    label: new Date(snapshot.updated_at).toLocaleTimeString("zh-CN", { hour12: false }),
    cpu: snapshot.system.cpu_percent,
    gpu: gpu.length ? gpu.reduce((sum, value) => sum + value, 0) / gpu.length : null,
    api_ms: snapshot.latency.api_ms,
    throughput: snapshot.throughput.qps,
  };
}
