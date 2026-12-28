import { gatewayFetch, parseEnvelope, requestEnvelope, type Gateway } from "./apiClient";
import type { HealthSnapshot } from "../types/api";
import type { MonitorOverview } from "../types/monitor";

export async function getHealth(gateway: Gateway): Promise<HealthSnapshot> {
  const response = await gatewayFetch(gateway, "/health", { signal: AbortSignal.timeout(8000) });
  const { data } = await parseEnvelope<HealthSnapshot>(response);
  if (typeof data?.ok !== "boolean" || !data.mysql || !data.redis || !data.python) {
    throw new Error("服务健康检查返回的数据不完整。");
  }
  return data;
}

export function getMonitorOverview(gateway: Gateway): Promise<MonitorOverview> {
  return requestEnvelope(gateway, "/v1/monitor/overview");
}
