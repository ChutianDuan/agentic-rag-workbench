import { useEffect, useRef } from "react";
import { ArrowUp, CircleNotch } from "@phosphor-icons/react";
import { modes, type Preferences } from "../../app/appState";
import type { Conversation } from "../../hooks/useConversation";
import type { DocumentListItem } from "../../types/document";

export function ChatInputBar({ conversation, preferences, onChange, ready }: {
  conversation: Conversation;
  preferences: Preferences;
  onChange: (next: Preferences) => void;
  ready: DocumentListItem[];
}) {
  const input = useRef<HTMLTextAreaElement>(null);
  const { draft, setDraft, docId, setDocId, pending, ask } = conversation;
  const { topK, mode } = preferences;
  const missing = mode !== "agent" && !ready.length;
  const unavailable = mode !== "agent" && docId !== 0 && !ready.some((doc) => doc.doc_id === docId);
  const disabled = !!pending || !draft.trim() || missing || unavailable;
  function send() {
    if (disabled) return;
    void ask(preferences);
    input.current?.focus();
  }
  useEffect(() => {
    const field = input.current;
    if (field) {
      field.style.height = "auto";
      field.style.height = Math.min(175, field.scrollHeight) + "px";
    }
  }, [draft]);

  return (
    <div className="composer">
      {unavailable && <p className="hint" role="status">文档 #{docId} 已不在可检索列表中，请重新选择文档范围。</p>}
      {missing && <p className="hint">当前列表没有可检索的文档。<a href="#documents" className="text-link">导入文档</a></p>}
      <textarea ref={input} aria-label="输入问题" value={draft} rows={2} placeholder="输入问题，Shift + Enter 换行"
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
            event.preventDefault();
            send();
          }
        }} />
      <div className="composer-actions">
        <select aria-label="问答方式" value={mode} disabled={!!pending}
          onChange={(event) => onChange({ ...preferences, mode: event.target.value as Preferences["mode"] })}>
          {modes.map(([value, name]) => <option key={value} value={value}>{name}</option>)}
        </select>
        {mode !== "agent" && <>
          <select aria-label="文档范围" className="doc-picker" value={docId} disabled={!!pending || (missing && !unavailable)}
            onChange={(event) => setDocId(Number(event.target.value))}>
            <option value="0">默认范围（最多 1000 份）</option>
            {unavailable && <option value={docId} disabled>文档 #{docId} 不可用</option>}
            {ready.map((item) => <option key={item.doc_id} value={item.doc_id}>{item.filename}</option>)}
          </select>
          <select aria-label="检索片段数" disabled={!!pending} value={topK}
            onChange={(event) => onChange({ ...preferences, topK: Number(event.target.value) })}>
            {Array.from({ length: 10 }, (_, i) => <option key={i} value={i + 1}>Top {i + 1}</option>)}
          </select>
        </>}
        <button className="button-primary" onClick={send} title="发送问题" aria-label="发送问题" disabled={disabled}>
          {pending === "chat" ? <CircleNotch className="spin" /> : <ArrowUp weight="bold" />}
        </button>
      </div>
    </div>
  );
}
