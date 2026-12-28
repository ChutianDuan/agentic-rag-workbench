import type { ApiEnvelope } from "../types/api";

export interface Gateway {
  baseUrl: string;
  key: string;
}

export function gatewayFetch(gateway: Gateway, path: string, init: RequestInit = {}) {
  const headers = new Headers(init.headers);
  if (gateway.key) headers.set(import.meta.env.VITE_GATEWAY_KEY_HEADER || "X-API-Key", gateway.key);
  const base = gateway.baseUrl.trim().replace(/\/$/, "");
  return fetch(base + path, { ...init, headers, redirect: "error" });
}

export async function parseEnvelope<T>(response: Response): Promise<ApiEnvelope<T>> {
  let payload;
  try {
    payload = await response.json();
  } catch {
    throw new Error(`网关未返回有效的 JSON（HTTP ${response.status}）`);
  }
  // 网关鉴权和限流返回字符串错误码，常规业务接口使用整数。
  const code = payload?.code;
  if ((!Number.isInteger(code) && !(typeof code === "string" && code.trim())) ||
      typeof payload.message !== "string" || !("data" in payload)) {
    throw new Error("网关响应缺少 code、message 或 data。");
  }
  return payload;
}

export class GatewayError extends Error {
  readonly status: number;

  constructor(status: number, { message, code, data }: ApiEnvelope<unknown>) {
    const details = data && typeof data === "object" ? data as Record<string, unknown> : {};
    const ids = [];
    for (const [key, label] of [["doc_id", "文档"], ["message_id", "消息"]] as const) {
      const id = details[key];
      if (typeof id === "number" && Number.isSafeInteger(id) && id > 0) ids.push(`${label} #${id}`);
    }
    const task = details.task_id;
    if (typeof task === "string" && /^[a-zA-Z0-9_-]{1,128}$/.test(task)) ids.push(`任务 ${task}`);
    const hint = ids.length ? `（${ids.join(" · ")}）` : "";
    const uncertain = status === 502 && (details.rolled_back === false || details.message_id || details.task_id);
    const reason = uncertain ? "投递结果待确认，请先在任务队列核对，避免重复提交。" : message;
    super((reason || `网关返回错误 ${code}`) + hint);
    this.status = status;
  }
}

export async function requestEnvelope<T>(gateway: Gateway, path: string, init?: RequestInit): Promise<T> {
  const response = await gatewayFetch(gateway, path, init);
  const payload = await parseEnvelope<T>(response);
  if (!response.ok || payload.code !== 0) {
    throw new GatewayError(response.status, payload);
  }
  return payload.data;
}
