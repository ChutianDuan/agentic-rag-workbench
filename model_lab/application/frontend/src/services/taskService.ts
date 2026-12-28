import { requestEnvelope, type Gateway } from "./apiClient";
import type { TaskListResponse, TaskRecord, TaskStatus } from "../types/task";

export function getTaskStatus(gateway: Gateway, taskId: string): Promise<TaskStatus> {
  return requestEnvelope<TaskStatus>(gateway, `/v1/tasks/${encodeURIComponent(taskId)}`);
}

export async function listTasks(gateway: Gateway, limit = 50): Promise<TaskRecord[]> {
  const payload = await requestEnvelope<TaskListResponse>(
    gateway,
    `/v1/tasks?limit=${encodeURIComponent(String(limit))}`,
  );
  return payload.items;
}
