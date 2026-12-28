import { useCallback, useEffect, useState } from "react";
import { AppShell } from "../components/layout/AppShell";
import { Notice } from "../components/common/Controls";
import { TrainingPage } from "../experiments/TrainingPage";
import { EvaluationPage } from "../experiments/EvaluationPage";
import { useConversation } from "../hooks/useConversation";
import { useResource } from "../hooks/useResource";
import { DocumentsPage } from "../pages/documents/DocumentsPage";
import { MonitorPage } from "../pages/monitor/MonitorPage";
import { SettingsPage } from "../pages/settings/SettingsPage";
import { TasksPage } from "../pages/tasks/TasksPage";
import { WorkspacePage } from "../pages/workspace/WorkspacePage";
import type { Gateway } from "../services/apiClient";
import { listDocuments } from "../services/documentService";
import { getHealth } from "../services/monitorService";
import { listLatestUsers } from "../services/userService";
import type { UserItem } from "../types/user";
import { DEFAULT_API_BASE_URL } from "./appConfig";
import type { Preferences } from "./appState";
import { useHashRoute, type AppRoute } from "./router";

interface UserAreaProps {
  gateway: Gateway;
  route: AppRoute;
  userId: number;
  preferences: Preferences;
  onChange: (next: Preferences) => void;
  onBusy: (busy: boolean) => void;
  onTask: (taskId: string) => void;
}

function UserArea({ gateway, userId, route, preferences, onChange, onBusy, onTask }: UserAreaProps) {
  const active = route === "workspace" || route === "documents";
  const conversation = useConversation(gateway, userId, route === "workspace");
  const [mutating, setMutating] = useState(false);
  const load = useCallback(() => listDocuments(gateway, userId), [gateway, userId]);
  const documents = useResource(load, route === "documents" ? 5000 : 15000, active && !!userId);
  useEffect(() => onBusy(mutating || conversation.pending === "chat"), [conversation.pending, mutating, onBusy]);

  if (!active) return null;
  return (
    <>
      {documents.error && <Notice>文档列表读取失败。{documents.error}</Notice>}
      {route === "documents" ? (
        <DocumentsPage gateway={gateway} userId={userId} documents={documents.data ?? []}
          refresh={documents.refresh} loading={documents.loading} onBusy={setMutating} onTask={onTask} />
      ) : (
        <WorkspacePage userId={userId} documents={documents.data ?? []} conversation={conversation}
          preferences={preferences} onChange={onChange} onTask={onTask} />
      )}
    </>
  );
}

export default function App() {
  const [route, navigate] = useHashRoute();
  const [gateway, setGateway] = useState<Gateway>({ baseUrl: DEFAULT_API_BASE_URL, key: "" });
  const [version, setVersion] = useState(0);
  const [user, selectUser] = useState<UserItem | null>(null);
  const selected = user?.id ?? 0;
  const [busy, setBusy] = useState(false);
  const [preferences, setPreferences] = useState<Preferences>({ mode: "agent", topK: 3 });
  const [taskId, setTaskId] = useState("");
  const health = useResource(useCallback(() => getHealth(gateway), [gateway]), 15000);
  const users = useResource(useCallback(() => listLatestUsers(gateway, 8), [gateway]), 0);

  useEffect(() => {
    if (!user && users.data?.length) selectUser(users.data[0]);
  }, [user, users.data]);

  const recent = users.data ?? [];
  const choices = user && !recent.some((item) => item.id === user.id) ? [user, ...recent] : recent;
  const available = health.error ? null : health.data;

  function connect(next: Gateway, first: UserItem | null) {
    selectUser(first);
    setTaskId("");
    setVersion((value) => value + 1);
    setGateway(next);
  }

  function openTask(id: string) {
    setTaskId(id);
    navigate("tasks");
  }

  return (
    <AppShell route={route} health={available} checked={!!health.data || !!health.error} refreshing={health.loading}
      onRefresh={() => { void health.refresh(); void users.refresh(); }}
      userId={selected ? String(selected) : ""} users={choices} busy={busy}
      onSelectUser={selectUser}>
      <TrainingPage active={route === "training"} />
      <EvaluationPage active={route === "evaluation"} />
      {users.error && ["workspace", "settings", "documents"].includes(route) &&
        <Notice>用户列表读取失败。{users.error} <a className="text-link" href="#settings">检查连接</a></Notice>}
      <UserArea key={version + "-" + selected} gateway={gateway} route={route} userId={selected}
        preferences={preferences} onChange={setPreferences} onBusy={setBusy} onTask={openTask} />
      {route === "tasks" && <TasksPage gateway={gateway} taskId={taskId} onSelect={setTaskId} />}
      {route === "monitor" && <MonitorPage gateway={gateway} health={available} />}
      {route === "settings" && <SettingsPage gateway={gateway} onConnect={connect} busy={busy}
        users={choices} selected={selected} onSelect={selectUser} refresh={users.refresh}
        preferences={preferences} onChange={setPreferences} />}
    </AppShell>
  );
}
