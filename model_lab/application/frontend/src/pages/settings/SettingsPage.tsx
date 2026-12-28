import { useState, type FormEvent } from "react";
import { Check, PlugsConnected, SlidersHorizontal, UserCircle, UserPlus } from "@phosphor-icons/react";
import { describeError, modes, type Preferences } from "../../app/appState";
import { PageTitle } from "../../components/common/PageTitle";
import { Notice, Selector } from "../../components/common/Controls";
import { GatewayError, type Gateway } from "../../services/apiClient";
import { getHealth } from "../../services/monitorService";
import { createUser, getUser, listLatestUsers } from "../../services/userService";
import type { UserItem } from "../../types/user";

interface Props {
  gateway: Gateway;
  onConnect: (value: Gateway, first: UserItem | null) => void;
  busy: boolean;
  users: UserItem[];
  selected: number;
  onSelect: (value: UserItem) => void;
  refresh: () => Promise<void>;
  preferences: Preferences;
  onChange: (next: Preferences) => void;
}

function gatewayAddress(input: string) {
  if (!input.trim()) return "";
  const url = new URL(input.trim());
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error("请填写 HTTP(S) 地址，请勿附带账号、查询参数或片段。");
  }
  return url.href.replace(/\/$/, "");
}

export function SettingsPage({ gateway, onConnect, busy, users, selected, onSelect, refresh, preferences, onChange }: Props) {
  const [address, setAddress] = useState(gateway.baseUrl);
  const [key, setKey] = useState(gateway.key);
  const [name, setName] = useState("");
  const [userId, setUserId] = useState("");
  const [action, setAction] = useState<"connecting" | "creating" | "selecting" | "">("");
  const [error, setError] = useState("");
  const [note, setNote] = useState("");
  const locked = busy || Boolean(action);

  async function connect(event: FormEvent) {
    event.preventDefault();
    setAction("connecting");
    setError("");
    setNote("");
    try {
      const next = { baseUrl: gatewayAddress(address), key: key.trim() };
      const health = await getHealth(next);
      const [first] = await listLatestUsers(next, 1);
      if (gateway.baseUrl !== next.baseUrl || gateway.key !== next.key) onConnect(next, first ?? null);
      else await refresh();
      setAddress(next.baseUrl);
      setNote(health.ok ? "连接已验证，网关与依赖服务正常。" : "已连接网关，部分依赖服务异常，请查看服务监控。");
    } catch (cause) {
      setError("连接验证失败。 " + describeError(cause));
    } finally {
      setAction("");
    }
  }

  async function addUser(event: FormEvent) {
    event.preventDefault();
    if (!name.trim()) return;
    setAction("creating");
    setError("");
    setNote("");
    try {
      const user = await createUser(gateway, name.trim());
      onSelect(user);
      setName("");
      await refresh();
      setNote(`已切换至 ${user.name} · 用户 ${user.id}`);
    } catch (cause) {
      setError(cause instanceof GatewayError && cause.status === 409 ? "该用户名已存在，请选择已有用户或更换名称。" : describeError(cause));
    } finally {
      setAction("");
    }
  }

  function choose(user: UserItem) {
    onSelect(user);
    setUserId("");
    setError("");
    setNote("已选择 " + user.name + " · 用户 " + user.id);
  }

  async function chooseById(event: FormEvent) {
    event.preventDefault();
    setAction("selecting");
    setError("");
    setNote("");
    try {
      choose(await getUser(gateway, Number(userId)));
    } catch (cause) {
      setError(cause instanceof GatewayError && cause.status === 404 ? "找不到此用户，请核对用户 ID。" : describeError(cause));
    } finally {
      setAction("");
    }
  }

  return (
    <>
      <PageTitle title="工作台设置" description="连接应用网关，选择当前用户和问答方式。" />
      {error && <Notice onClose={() => setError("")}>{error}</Notice>}
      {note && <p className="file-info" role="status">{note}</p>}
      <div className="settings-grid">
        <div className="panel-stack">
          <section className="panel">
            <h2><PlugsConnected />网关连接</h2>
            <form onSubmit={connect} className="field-stack">
              <label>网关地址<input type="url" placeholder="留空使用同源代理" value={address} disabled={locked}
                onChange={(e) => { setAddress(e.target.value); setKey(""); setNote(""); }} /></label>
              <label>网关密钥<input type="password" autoComplete="off" value={key} disabled={locked}
                placeholder="仅在网关启用鉴权时填写" onChange={(e) => { setKey(e.target.value); setNote(""); }} /></label>
              <p className="hint">密钥仅在当前页面内存中使用。修改地址会清空输入框，请核实目标后再填写。</p>
              <div className="actions">
                <button className="button-primary" disabled={locked}>{action === "connecting" ? "验证中…" : "验证并连接"}</button>
                <button className="button-secondary" type="button" disabled={locked}
                  onClick={() => { setAddress(gateway.baseUrl); setKey(gateway.key); setError(""); setNote(""); }}>撤销修改</button>
              </div>
            </form>
          </section>
          <section className="panel">
            <h2><SlidersHorizontal />问答参数</h2>
            <div className="field-stack">
              <Selector variant="segmented" label="问答方式" options={modes} value={preferences.mode}
                onChange={(mode) => onChange({ ...preferences, mode })} />
              <label className="range-field">检索片段数 · Top K
                <output>{preferences.topK}</output>
                <input aria-label="检索片段数" type="range" min="1" max="10" value={preferences.topK}
                  disabled={preferences.mode === "agent"} onChange={(e) => onChange({ ...preferences, topK: Number(e.target.value) })} />
              </label>
              <p className="hint">{preferences.mode === "agent" ? "Agent 自主选择工具，检索范围限定为当前用户。片段数由服务端决定。" :
                "下一次提问时生效。检索问答实时返回文本，异步任务通过队列生成回答。"}</p>
            </div>
          </section>
        </div>
        <section className="panel">
          <h2><UserCircle />当前用户</h2>
          <p className="hint">按用户查看文档和最近会话。任务和监控展示网关全局数据。</p>
          <div className="settings-users">
            {users.map((user) => (
              <button key={user.id} type="button" disabled={locked} aria-pressed={user.id === selected} onClick={() => choose(user)}>
                <span className="avatar">{Array.from(user.name)[0]}</span><span className="truncate">{user.name}</span>
                <small>#{user.id}</small>{user.id === selected && <Check weight="bold" />}
              </button>
            ))}
            {!users.length && <p className="hint">暂无最近用户，可在下方创建。</p>}
          </div>
          <form className="settings-row" onSubmit={chooseById}>
            <label>按用户 ID 切换<input type="number" required disabled={locked} min="1" max={Number.MAX_SAFE_INTEGER} value={userId}
              placeholder={selected ? String(selected) : "输入已有 ID"} onChange={(e) => setUserId(e.target.value)} /></label>
            <button className="button-secondary" disabled={locked || !userId}>{action === "selecting" ? "查找中…" : "切换"}</button>
          </form>
          <form className="settings-row" onSubmit={addUser}>
            <label>新用户名称<input required maxLength={64} value={name} placeholder="输入名称" onChange={(e) => setName(e.target.value)} /></label>
            <button className="button-primary" disabled={locked || !name.trim()}><UserPlus />创建用户</button>
          </form>
          {busy && <p className="hint">当前请求完成后即可切换用户和网关。</p>}
        </section>
      </div>
    </>
  );
}
