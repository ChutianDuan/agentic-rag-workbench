import { useState } from "react";
import { CaretRight, FilePdf, FileText } from "@phosphor-icons/react";
import { DOCUMENT_LIST_LIMIT } from "../../app/appConfig";
import { documentState } from "../../app/appState";
import { Selector } from "../common/Controls";
import { EmptyState } from "../common/EmptyState";
import { SearchField } from "../common/SearchField";
import type { DocumentListItem } from "../../types/document";
import { formatBytes, formatDateTime, formatNumber } from "../../utils/format";

const filters = [["all", "全部"], ["ready", "可检索"], ["processing", "处理中"], ["failed", "失败"]] as const;
const stages: Record<string, string> = { not_indexed: "待处理", parsing: "解析中", parsed: "待索引", indexing: "索引中" };

export function DocumentState({ item }: { item: DocumentListItem }) {
  const state = documentState(item);
  return <span className="with-dot">
    <i className={"dot " + (state === "ready" ? "ok" : state === "failed" ? "error" : "active")} />
    {state === "ready" ? "可检索" : state === "failed" ? "失败" : stages[item.index_status] ?? "处理中"}
  </span>;
}

export function DocumentTable({ documents, onOpen }: {
  documents: DocumentListItem[];
  onOpen: (id: number) => void;
}) {
  const [filter, setFilter] = useState<typeof filters[number][0]>("all");
  const [query, setQuery] = useState("");
  const matching = documents.filter((item) => (filter === "all" || filter === documentState(item)) &&
    (item.filename + " #" + item.doc_id).toLowerCase().includes(query.trim().toLowerCase()));
  return (
    <section aria-label="用户文档">
      <div className="table-controls">
        <Selector label="索引状态" value={filter} options={filters} onChange={setFilter} variant="segmented" />
        <SearchField label="搜索文件名或编号" value={query} onChange={setQuery} />
      </div>
      {!matching.length ? <EmptyState title="没有匹配的文档" description="尝试其他关键词，或切换索引状态。" /> :
        <div className="table-wrap data-table doc-table">
          <table>
            <thead><tr><th>文档名称</th><th>索引状态</th><th>片段数</th><th>大小</th><th>加入时间</th><th aria-label="详情" /></tr></thead>
            <tbody>{matching.map((item) => {
              const Icon = item.mime === "application/pdf" ? FilePdf : FileText;
              return (
                <tr key={item.doc_id} className="interactive-row" onClick={() => onOpen(item.doc_id)}>
                  <td><button type="button" className="item-name" title={item.filename}>
                    <Icon size={22} /><span className="truncate">{item.filename}</span><small>#{item.doc_id}</small>
                  </button></td>
                  <td><DocumentState item={item} /></td>
                  <td>{formatNumber(item.chunks)}</td><td>{formatBytes(item.size_bytes)}</td>
                  <td>{formatDateTime(item.created_at)}</td><td><CaretRight size={17} /></td>
                </tr>
              );
            })}</tbody>
          </table>
        </div>}
      {matching.length !== documents.length && <p className="table-note">显示 {matching.length} / {documents.length} 份文档</p>}
      {documents.length === DOCUMENT_LIST_LIMIT && <p className="table-note">筛选与搜索范围为最近 {DOCUMENT_LIST_LIMIT} 份文档。</p>}
    </section>
  );
}
