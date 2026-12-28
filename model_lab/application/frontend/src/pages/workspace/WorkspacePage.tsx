import { useState } from "react";
import { DOCUMENT_LIST_LIMIT } from "../../app/appConfig";
import { ArrowClockwise, ArrowRight, FileText, Plus } from "@phosphor-icons/react";
import { documentState, type Preferences } from "../../app/appState";
import { AgentTracePanel } from "../../components/AgentTracePanel";
import { Notice, Selector } from "../../components/common/Controls";
import { PageTitle } from "../../components/common/PageTitle";
import { ChatInputBar } from "../../components/workspace/ChatInputBar";
import { MessageList } from "../../components/workspace/MessageList";
import type { Conversation } from "../../hooks/useConversation";
import type { DocumentListItem } from "../../types/document";
import { formatNumber } from "../../utils/format";

const panels = [["trace", "执行轨迹"], ["sources", "可检索文档"]] as const;
interface Props {
  userId: number;
  documents: DocumentListItem[];
  conversation: Conversation;
  preferences: Preferences;
  onChange: (next: Preferences) => void;
  onTask: (id: string) => void;
}

export function WorkspacePage({ userId, documents, conversation, preferences, onChange, onTask }: Props) {
  const [panel, setPanel] = useState<typeof panels[number][0]>("trace");
  const { messages, current, sessions, error, pending, rows, task, clearError, openHistory, startNew } = conversation;
  const ready = documents.filter((doc) => documentState(doc) === "ready");
  const names = new Map(ready.map((doc) => [doc.doc_id, doc.filename]));
  const answer = [...messages].reverse().find((item) => item.role === "assistant" && item.status === "SUCCESS");
  const runId = answer?.meta?.agent_run_id;
  const active = current?.session_id ?? 0;
  if (!userId) return (
    <PageTitle title="知识问答" description="先在工作台设置中选择或创建用户，便可保存会话并使用自己的文档。"
      action={<a href="#settings" className="button-primary">设置用户<ArrowRight /></a>} />
  );

  return (
    <>
      <PageTitle title="知识问答" action={<>
        <div className="session-picker">
          <select aria-label="最近会话" disabled={!!pending} value={active}
            onChange={(event) => {
              const selected = sessions.find((item) => item.session_id === Number(event.target.value));
              if (selected) void openHistory(selected);
            }}>
            {!active && <option value={0}>新会话</option>}
            {sessions.map((item) => <option value={item.session_id} key={item.session_id}>
              #{item.session_id} · {item.title}
            </option>)}
          </select>
          <button className="icon-button" aria-label="刷新会话" title="刷新会话" disabled={!!pending}
            onClick={() => void openHistory(current ?? undefined)}><ArrowClockwise className={pending === "history" ? "spin" : ""} /></button>
        </div>
        <button className="button-primary" disabled={!!pending} onClick={startNew}><Plus />新建会话</button>
      </>} />
      {error && <Notice onClose={clearError}>{error}</Notice>}
      <div className="workspace-grid">
        <section className="panel chat-panel" aria-label="知识问答">
          <MessageList key={active} messages={messages} names={names} loading={pending === "history"} />
          <ChatInputBar conversation={conversation} preferences={preferences} ready={ready} onChange={onChange} />
        </section>
        <aside className="panel chat-inspector">
          <Selector label="会话信息" value={panel} options={panels} onChange={setPanel} />
          {panel === "trace" ? <>
            {task && <div className="file-info">
              异步任务 · {task.progress}%<button className="text-link" onClick={() => onTask(task.task_id)}>查看任务<ArrowRight /></button>
            </div>}
            {rows.length ? <AgentTracePanel rows={rows} /> : answer ? <>
              <h3>最近一次回答</h3>
              <dl className="answer-summary">
                {typeof runId === "number" && <div><dt>Agent 运行</dt><dd>#{runId}</dd></div>}
                <div><dt>消息编号</dt><dd>#{answer.message_id}</dd></div>
                <div><dt>引用片段</dt><dd>{answer.citations.length}</dd></div>
                {typeof answer.meta?.retrieval_ms === "number" &&
                  <div><dt>检索耗时</dt><dd>{answer.meta.retrieval_ms} ms</dd></div>}
              </dl>
            </> : <p className="hint">在此查看最新提问的工具调用、回答生成和连接恢复记录。</p>}
          </> : <>
            <div className="section-heading">
              <strong>{ready.length} 份文档</strong><a href="#documents" className="text-link">管理文档<ArrowRight /></a>
            </div>
            {ready.map((item) => <div key={item.doc_id} className="item-name" title={item.filename}>
              <FileText /><span className="truncate">{item.filename}</span><small>{formatNumber(item.chunks)} 段</small>
            </div>)}
            <p className="hint">默认检索当前用户最近 1000 份可用索引。检索问答和异步任务可从最近 {DOCUMENT_LIST_LIMIT} 份文档中指定一份。</p>
          </>}
        </aside>
      </div>
    </>
  );
}
