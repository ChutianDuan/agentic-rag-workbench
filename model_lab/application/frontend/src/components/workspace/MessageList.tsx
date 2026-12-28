import { useLayoutEffect, useRef, useState } from "react";
import { ArrowDown, ChatText, Quotes } from "@phosphor-icons/react";
import type { ChatMessage } from "../../types/message";
import type { Citation } from "../../types/citation";
import { formatDurationMs, formatScore } from "../../utils/format";
import { CopyButton, Modal } from "../common/Controls";

interface Props {
  messages: ChatMessage[];
  names: Map<number, string>;
  loading: boolean;
}

function Answer({ message, names }: { message: ChatMessage; names: Map<number, string> }) {
  const [selected, setSelected] = useState<Citation | null>(null);
  const { content, citations, meta, status } = message;
  const incomplete = typeof meta?.citation_count === "number" && meta.citation_count !== citations.length;
  const title = (citation: Citation) => names.get(citation.doc_id) ?? "文档 #" + citation.doc_id;
  const latency = typeof meta?.e2e_latency_ms === "number" ? formatDurationMs(meta.e2e_latency_ms) : "";
  const tokens = typeof meta?.total_tokens === "number" && meta.total_tokens + " tokens";
  return (
    <div className="answer">
      <div className="answer-head"><img src="/mark.svg" alt="" width={20} height={20} />
        <strong>{meta?.answer_source === "agent" ? "Agent" : "Model Lab"}</strong>
        <small>{[meta?.llm_model, latency, tokens].filter(Boolean).join(" · ")}</small>
      </div>
      <div className="message-text">
        {incomplete ? content : content.split(/(\[(?:Chunk )?\d+\])/i).map((part, index) => {
          const cite = index % 2 ? citations[Number(part.match(/\d+/)?.[0]) - 1] : null;
          return cite ? <button key={index} className="citation-marker" title={cite.snippet} onClick={() => setSelected(cite)}>{part}</button> : part;
        })}
        {status === "PROCESSING" && <span className="writing" role="status">{!content && "生成中"}</span>}
        {status === "FAILURE" && <span className="hint"> 本次回答未完成</span>}
      </div>
      {incomplete && <p className="hint">部分引用已不可用，正文编号与现存来源无法逐一对应。</p>}
      {!!citations.length && <div className="references">
        {citations.map((citation, i) => (
          <button key={i} title={citation.snippet} onClick={() => setSelected(citation)}>
            <Quotes weight="fill" /><span className="truncate">{!incomplete && `${i + 1} · `}{title(citation)}</span>
          </button>
        ))}
      </div>}
      {status === "SUCCESS" && content && <CopyButton label="复制回答" value={content} />}
      {selected && <Modal title="引用原文" onClose={() => setSelected(null)}>
        <h3 className="long-value">{title(selected)}</h3>
        <p className="hint">文档 #{selected.doc_id} · 片段 {selected.chunk_index + 1} · 检索得分 {formatScore(selected.score)}</p>
        <blockquote className="source-text">{selected.snippet}</blockquote>
        <div className="actions"><CopyButton value={selected.snippet} label="复制片段" /></div>
      </Modal>}
    </div>
  );
}

export function MessageList({ messages, names, loading }: Props) {
  const log = useRef<HTMLDivElement>(null);
  const [follow, setFollow] = useState(true);
  const latest = messages[messages.length - 1];
  useLayoutEffect(() => {
    if (follow && log.current) log.current.scrollTop = log.current.scrollHeight;
  }, [follow, latest]);
  useLayoutEffect(() => {
    const box = log.current;
    if (!box || !follow) return;
    const observer = new ResizeObserver(() => { box.scrollTop = box.scrollHeight; });
    observer.observe(box);
    return () => observer.disconnect();
  }, [follow]);
  return (
    <div className="message-viewport">
      <div className="message-list" ref={log} role="log" aria-label="会话消息"
        onScroll={(event) => {
          const box = event.currentTarget;
          setFollow(box.scrollHeight - box.scrollTop - box.clientHeight < 48);
        }}>
        {!messages.length && <div className="empty-state chat-empty">
          <ChatText size={40} />
          <strong>{loading ? "读取会话中…" : "从一个问题开始"}</strong>
          {!loading && <p>{names.size ? "提问后可展开引用，核对文档中的原文。" : "可直接与 Agent 对话，或先到文档库导入资料。"}</p>}
        </div>}
        {messages.map((item) => item.role === "assistant"
          ? <Answer message={item} key={item.message_id} names={names} />
          : <p className={"message-text " + (item.role === "user" ? "question" : "hint")} key={item.message_id}>
            {item.content}
            {item.role === "user" && item.status !== "SUCCESS" && (
              <small role="status">{item.status === "FAILURE" ? "本次请求未完成" :
                item.status === "PROCESSING" ? "正在生成回答" : "等待处理"}</small>
            )}
          </p>)}
      </div>
      {!follow && <button className="button-secondary jump-end" onClick={() => setFollow(true)}><ArrowDown />回到最新</button>}
    </div>
  );
}
