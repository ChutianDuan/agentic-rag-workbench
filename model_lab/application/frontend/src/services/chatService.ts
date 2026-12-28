/** 会话请求与 SSE 客户端：解析事件、分发业务回调，并在已有运行上恢复断开的连接。 */
import { GatewayError, gatewayFetch, parseEnvelope, requestEnvelope, type Gateway } from "./apiClient";
import type { ChatMessage } from "../types/message";
import type { ChatSubmitData, MessageListData, Session } from "../types/session";

export function createSession(
  gateway: Gateway,
  userId: number,
  title: string,
): Promise<Session> {
  return requestEnvelope<Session>(gateway, "/v1/sessions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_id: userId, title }),
  });
}

export async function listSessions(gateway: Gateway, userId: number): Promise<Session[]> {
  const data = await requestEnvelope<{ items: Session[] }>(gateway, `/v1/sessions?user_id=${userId}&limit=50`);
  return data.items;
}

export function submitChat(
  gateway: Gateway,
  sessionId: number,
  content: string,
  topK: number,
  docIds?: number[],
): Promise<ChatSubmitData> {
  return requestEnvelope<ChatSubmitData>(
    gateway,
    `/v1/sessions/${sessionId}/messages`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content, top_k: topK, doc_ids: docIds }),
    },
  );
}

export async function listMessages(gateway: Gateway, sessionId: number): Promise<ChatMessage[]> {
  const data = await requestEnvelope<MessageListData>(
    gateway,
    `/v1/sessions/${sessionId}/messages`,
  );
  return data.items;
}

export interface StreamChatRequest {
  session_id: number;
  doc_ids?: number[];
  content: string;
  top_k: number;
}

export interface StreamChatDoneMeta {
  run_id?: number;
  assistant_message_id?: number;
  answer_source?: string;
  context_mode?: string;
  retrieved_count?: number;
  citation_count?: number;
  retrieval_ms?: number;
  lancedb_ms?: number;
  rerank_ms?: number;
  raw_hit_count?: number;
  ttft_ms?: number;
  e2e_latency_ms?: number;
  prompt_tokens?: number;
  completion_tokens?: number;
  total_tokens?: number;
  cost_usd?: number;
  no_context?: boolean;
  doc_ids?: number[];
  steps_used?: number;
}

export interface AgentChatStreamRequest {
  session_id: number;
  message: string;
  trace_id: string;
}

export interface AgentStepEvent {
  type: "agent_step";
  run_id?: number;
  step_id?: number;
  step_index?: number;
  step_type?: string;
  name?: string;
  status?: string;
  decision?: string;
  answer?: string;
  latency_ms?: number;
  tool_call_count?: number;
  [key: string]: unknown;
}

export interface AgentToolCallEvent {
  type: "tool_call";
  run_id?: number;
  step_id?: number;
  tool_call_row_id?: number;
  tool_call_id?: string;
  tool_name?: string;
  arguments?: unknown;
  status?: string;
  latency_ms?: number;
  [key: string]: unknown;
}

export interface AgentToolResultEvent {
  type: "tool_result";
  run_id?: number;
  step_id?: number;
  tool_call_row_id?: number;
  tool_call_id?: string;
  tool_name?: string;
  arguments?: unknown;
  result?: unknown;
  status?: string;
  error_message?: string;
  latency_ms?: number;
  [key: string]: unknown;
}

export interface AgentFinalEvent {
  type: "final";
  run_id?: number;
  message_id?: number;
  answer: string;
  citations?: unknown[];
  steps_used?: number;
  e2e_latency_ms?: number;
  [key: string]: unknown;
}

export interface StreamTransportEvent {
  type: string;
  eventId: string;
  payload: Record<string, unknown>;
}

export interface StreamResumeEvent {
  lastEventId: string;
  attempt: number;
}

export interface StreamChatCallbacks {
  onDelta?: (delta: string) => void;
  onDone?: (meta: StreamChatDoneMeta) => void;
  onAgentStep?: (event: AgentStepEvent) => void;
  onToolCall?: (event: AgentToolCallEvent) => void;
  onToolResult?: (event: AgentToolResultEvent) => void;
  onFinal?: (event: AgentFinalEvent) => void;
  onTransportEvent?: (event: StreamTransportEvent) => void;
  onResume?: (event: StreamResumeEvent) => void;
}

function parseFrame(raw: string, last: string | null): StreamTransportEvent | null {
  const lines = raw.split("\n");
  const data = lines.filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trimStart());
  if (!data.length) return null;  // SSE 心跳
  const id = lines.find((line) => line.startsWith("id:"))?.slice(3).trim();
  if (!id || !/^\d+$/.test(id) || !Number.isSafeInteger(Number(id)) || (last !== null && Number(id) <= Number(last))) {
    throw new Error("流式事件编号缺失或顺序错误。");
  }
  const payload = JSON.parse(data.join("\n"));
  if (typeof payload?.type !== "string" || !payload.type) throw new Error("流式事件缺少 type。");
  return { type: payload.type, eventId: id, payload };
}

function dispatch({ type, payload }: StreamTransportEvent, callbacks: StreamChatCallbacks) {
  switch (type) {
    case "error": throw new Error(String(payload.message || "流式请求失败。"));
    case "delta": callbacks.onDelta?.(String(payload.delta ?? "")); break;
    case "done": callbacks.onDone?.((payload.meta ?? {}) as StreamChatDoneMeta); break;
    case "agent_step": callbacks.onAgentStep?.(payload as AgentStepEvent); break;
    case "tool_call": callbacks.onToolCall?.(payload as AgentToolCallEvent); break;
    case "tool_result": callbacks.onToolResult?.(payload as AgentToolResultEvent); break;
    case "final": callbacks.onFinal?.(payload as AgentFinalEvent); break;
  }
}

/** 仅对已有运行重连。错误帧、HTTP 错误和协议错误都不会重放提问。 */
async function streamSse(
  gateway: Gateway,
  path: string,
  initial: StreamChatRequest | AgentChatStreamRequest,
  callbacks: StreamChatCallbacks,
): Promise<void> {
  let last: string | null = null;
  let messageId: number | undefined;
  const chat = "content" in initial;
  for (let attempt = 0; attempt <= 3; attempt += 1) {
    const cursor = last;
    const headers: Record<string, string> = { "Content-Type": "application/json", Accept: "text/event-stream" };
    if (cursor !== null) headers["Last-Event-ID"] = cursor;
    const body = chat && cursor !== null
      ? { session_id: initial.session_id, user_message_id: messageId, doc_ids: initial.doc_ids, top_k: initial.top_k }
      : initial;
    let response: Response;
    if (attempt) await new Promise((resolve) => setTimeout(resolve, 250 * attempt));
    try {
      response = await gatewayFetch(gateway, path, { method: "POST", headers, body: JSON.stringify(body) });
    } catch (error) {
      if (attempt && attempt < 3) continue;
      throw error;
    }
    if (!response.ok) {
      throw new GatewayError(response.status, await parseEnvelope(response));
    }
    if (!response.body || response.headers.get("Content-Type")?.split(";", 1)[0].trim().toLowerCase() !== "text/event-stream") {
      throw new Error("网关未返回事件流。");
    }
    if (chat && !attempt) {
      const id = Number(response.headers.get("X-User-Message-ID"));
      if (Number.isSafeInteger(id) && id > 0) messageId = id;
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let resumed = false;
    try {
      while (true) {
        // 网络可能按任意字节断开。保留跨块的 UTF-8 和 CRLF，断线丢弃未结束的半帧。
        const chunk = await reader.read().catch(() => null);
        if (!chunk || chunk.done) break;
        buffer = (buffer + decoder.decode(chunk.value, { stream: true })).replace(/\r\n/g, "\n");
        const frames = buffer.split("\n\n");
        buffer = frames.pop()!;
        for (const raw of frames) {
          const event = parseFrame(raw, last);
          if (!event) continue;
          if (cursor !== null && !resumed && event.type !== "error") {
            callbacks.onResume?.({ lastEventId: cursor, attempt });
            resumed = true;
          }
          last = event.eventId;
          callbacks.onTransportEvent?.(event);
          dispatch(event, callbacks);
          if (event.type === "done") return;
        }
      }
    } finally {
      void reader.cancel().catch(() => undefined);
    }
    if (last === null || (chat && !messageId)) break;
  }
  throw new Error("连接在回答完成前中断，请刷新会话查看已保存的消息。");
}

export function streamChat(gateway: Gateway, request: StreamChatRequest, callbacks: StreamChatCallbacks = {}) {
  return streamSse(gateway, "/v1/chat/stream", request, callbacks);
}

export function streamAgentChat(gateway: Gateway, request: AgentChatStreamRequest, callbacks: StreamChatCallbacks = {}) {
  return streamSse(gateway, "/v1/agent/chat/stream", request, callbacks);
}
