import { requestEnvelope, type Gateway } from "./apiClient";
import type { UserItem, UserListData } from "../types/user";

export function createUser(gateway: Gateway, name: string): Promise<UserItem> {
  return requestEnvelope<UserItem>(gateway, "/v1/users", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
}

export function getUser(gateway: Gateway, id: number): Promise<UserItem> {
  return requestEnvelope<UserItem>(gateway, `/v1/users/${id}`);
}

export async function listLatestUsers(gateway: Gateway, limit = 6): Promise<UserItem[]> {
  const data = await requestEnvelope<UserListData>(
    gateway,
    `/v1/users/latest?limit=${encodeURIComponent(String(limit))}`,
  );
  return data.items;
}
