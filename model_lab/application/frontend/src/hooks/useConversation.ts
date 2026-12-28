import { useCallback, useEffect, useRef, useState } from "react";
import { POLL_INTERVAL_MS, POLL_MAX_ROUNDS } from "../app/appConfig";
import { buildLocalMessage, describeError, type Preferences } from "../app/appState";
import type { Gateway } from "../services/apiClient";
import {
  createSession, listMessages, listSessions, streamAgentChat, streamChat, submitChat, type StreamChatCallbacks,
} from "../services/chatService";
import { getTaskStatus } from "../services/taskService";
import type { ChatMessage } from "../types/message";
import type { Session } from "../types/session";
import type { TaskStatus } from "../types/task";
import { normalizeCitations, useAgentTrace } from "./useAgentTrace";

async function waitForAnswer(gateway: Gateway, taskId: string, update: (task: TaskStatus) => void) {
  for (let i = 0; i < POLL_MAX_ROUNDS; i++) {
    const task = await getTaskStatus(gateway, taskId);
    update(task);
    if (task.state === "SUCCESS") return;
    if (task.state === "FAILURE") throw new Error(task.error || "生成任务失败。");
    await new Promise((resolve) => window.setTimeout(resolve, POLL_INTERVAL_MS));
  }
  throw new Error("等待回答超时，请在任务队列查看进度。");
}

export function useConversation(gateway: Gateway, userId: number, active: boolean) {
  const [sessions, setSessions] = useState<Session[]>([]);
  const [current, setCurrent] = useState<Session | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [draft, setDraft] = useState("");
  const [docId, setDocId] = useState(0);
  const [error, setError] = useState("");
  const [pending, setPending] = useState<"history" | "chat" | null>(null);
  const [task, setTask] = useState<TaskStatus | null>(null);
  const initialized = useRef(false);
  const trace = useAgentTrace();
  const { setAgentTraceRows } = trace;

  const openHistory = useCallback(async (selection?: Session | null) => {
    setPending("history");
    setError("");
    try {
      const items = await listSessions(gateway, userId);
      const target = selection === undefined ? items[0] : selection;
      const history = target ? await listMessages(gateway, target.session_id) : [];
      setSessions(items);
      setCurrent(target ?? null);
      setMessages(history);
      setAgentTraceRows([]);
      setTask(null);
    } catch (cause) {
      setError(describeError(cause));
    } finally {
      setPending(null);
    }
  }, [gateway, userId, setAgentTraceRows]);

  // 用户切换由父级 key 隔离，切页保留当前草稿、流式生成和执行轨迹。
  useEffect(() => {
    if (active && userId && !initialized.current) {
      initialized.current = true;
      void openHistory();
    }
  }, [active, openHistory, userId]);

  // 其他窗口发起的提问可能先于回答入库。只回读当前会话，绝不重新提交。
  const sessionId = current?.session_id;
  const awaitingReply = messages.some((item) => item.role === "user" &&
    (item.status === "PENDING" || item.status === "PROCESSING"));
  useEffect(() => {
    if (!active || pending || !sessionId || !awaitingReply) return;
    let stopped = false;
    let rounds = 0;
    let timer: number;
    const refresh = async () => {
      try {
        const history = await listMessages(gateway, sessionId);
        if (stopped) return;
        setMessages(history);
        if (++rounds < POLL_MAX_ROUNDS) timer = window.setTimeout(refresh, POLL_INTERVAL_MS);
      } catch (cause) {
        if (!stopped) setError("会话更新失败，请刷新会话。" + describeError(cause));
      }
    };
    timer = window.setTimeout(refresh, POLL_INTERVAL_MS);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [active, awaitingReply, gateway, pending, sessionId]);

  function startNew() {
    setCurrent(null);
    setMessages([]);
    setError("");
    setTask(null);
    setAgentTraceRows([]);
  }

  async function ask({ mode, topK }: Preferences) {
    const docIds = mode !== "agent" && docId ? [docId] : undefined;
    const question = draft.trim();
    if (!userId || pending || !question) return;
    setPending("chat");
    setError("");
    setTask(null);
    setAgentTraceRows([]);
    setDraft("");
    let session = current;
    let placeholder: ChatMessage | undefined;
    let completed = false;
    let frame: number | undefined;
    let text = "";

    function patchAnswer(patch: Partial<ChatMessage>) {
      const id = placeholder?.message_id;
      setMessages((items) => items.map((item) => item.message_id === id ? { ...item, ...patch } : item));
    }
    function flush() {
      if (frame !== undefined) window.cancelAnimationFrame(frame);
      frame = undefined;
      patchAnswer({ content: text });
    }
    try {
      if (!session) {
        const title = Array.from(question.replace(/\s+/g, " ")).slice(0, 30).join("");
        session = await createSession(gateway, userId, title);
        setCurrent(session);
        const created = session;
        setSessions((items) => [created, ...items].slice(0, 50));
      }
      const id = session.session_id;
      const user = buildLocalMessage(id, "user", question);
      const reply = buildLocalMessage(id, "assistant", "");
      placeholder = reply;
      setMessages((items) => [...items, user, reply]);
      if (mode === "async") {
        const submitted = await submitChat(gateway, id, question, topK, docIds);
        await waitForAnswer(gateway, submitted.task_id, setTask);
      } else {
        const callbacks: StreamChatCallbacks = {
          onDelta(delta) {
            text += delta;
            frame ??= window.requestAnimationFrame(flush);
          },
          onAgentStep: trace.handleAgentStepEvent,
          onToolCall: trace.handleAgentToolCallEvent,
          onToolResult: trace.handleAgentToolResultEvent,
          onFinal(event) {
            text = event.answer;
            patchAnswer({ citations: normalizeCitations(event.citations) });
          },
          onTransportEvent: trace.handleStreamTransportEvent,
          onResume: trace.handleStreamResume,
          onDone(meta) {
            flush();
            patchAnswer({ status: "SUCCESS", meta: { ...meta } });
          },
        };
        if (mode === "agent") {
          const traceId = Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) => n.toString(16).padStart(8, "0")).join("");
          await streamAgentChat(gateway, { session_id: id, message: question, trace_id: traceId }, callbacks);
        } else {
          await streamChat(gateway, { session_id: id, content: question, top_k: topK, doc_ids: docIds }, callbacks);
        }
      }
      completed = true;
      // done 之后回读同一会话，使用持久化的消息 ID、引用和推理指标。
      const history = await listMessages(gateway, id);
      setMessages(history);
      const recent = { ...session, message_count: history.length };
      setSessions((items) => [recent, ...items.filter((item) => item.session_id !== id)].slice(0, 50));
    } catch (cause) {
      if (completed) {
        setError("回答已保存，读取最新消息失败。" + describeError(cause));
        if (mode === "async") patchAnswer({ status: "SUCCESS", content: "任务已完成，请刷新会话。" });
      } else {
        if (placeholder) patchAnswer({ content: text, status: "FAILURE" });
        setDraft((value) => value || question);
        setError(describeError(cause));
        setAgentTraceRows((rows) => rows.map((row) => row.status === "RUNNING" ? { ...row, status: "ERROR" } : row));
      }
    } finally {
      if (frame !== undefined) window.cancelAnimationFrame(frame);
      setPending(null);
    }
  }
  return {
    sessions, current, messages, draft, setDraft, docId, setDocId, pending, error, task, rows: trace.agentTraceRows,
    ask, startNew, openHistory, clearError: () => setError(""),
  };
}
export type Conversation = ReturnType<typeof useConversation>;
