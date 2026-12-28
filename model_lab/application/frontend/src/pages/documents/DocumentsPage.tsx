import { useCallback, useState } from "react";
import { DOCUMENT_LIST_LIMIT } from "../../app/appConfig";
import { ArrowRight, FolderOpen, Trash, UploadSimple } from "@phosphor-icons/react";
import { describeError, documentState } from "../../app/appState";
import { Modal, Notice } from "../../components/common/Controls";
import { PageTitle } from "../../components/common/PageTitle";
import { RefreshButton } from "../../components/common/RefreshButton";
import { DocumentState, DocumentTable } from "../../components/documents/DocumentTable";
import { UploadDialog } from "../../components/documents/UploadDialog";
import { useResource } from "../../hooks/useResource";
import type { Gateway } from "../../services/apiClient";
import { deleteDocument, getDocumentDetail, uploadDocument } from "../../services/documentService";
import type { DocumentListItem, UploadDocumentResponse } from "../../types/document";
import { formatBytes, formatDateTime, formatNumber } from "../../utils/format";

interface Props {
  gateway: Gateway;
  userId: number;
  documents: DocumentListItem[];
  refresh: () => Promise<void>;
  loading: boolean;
  onBusy: (busy: boolean) => void;
  onTask: (taskId: string) => void;
}

function Details({ item, gateway, onClose, onDelete }: {
  item: DocumentListItem;
  gateway: Gateway;
  onClose: () => void;
  onDelete: () => Promise<void>;
}) {
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const id = item.doc_id;
  const details = useResource(useCallback(() => getDocumentDetail(gateway, id), [gateway, id]), 0);
  const data = details.data ?? item;

  async function remove() {
    setBusy(true);
    try {
      await onDelete();
      onClose();
    } catch (cause) {
      setError(describeError(cause));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title={confirm ? "确认删除文档" : "文档详情"} onClose={onClose}>
      <h3 className="long-value">{item.filename}</h3>
      {confirm ? (
        <p>将删除文档 #{id}、索引、{item.chunks ?? 0} 个片段及相关引用。此操作无法撤销。</p>
      ) : (
        <>
          <dl className="values detail-values">
            <div><dt>索引状态</dt><dd><DocumentState item={item} /></dd></div>
            <div><dt>片段数</dt><dd>{formatNumber(item.chunks)}</dd></div>
            <div><dt>文档编号</dt><dd>#{id}</dd></div>
            <div><dt>文件大小</dt><dd>{formatBytes(data.size_bytes)}</dd></div>
            <div><dt>文件类型</dt><dd>{data.mime}</dd></div>
            <div><dt>最后更新</dt><dd>{formatDateTime(item.updated_at)}</dd></div>
          </dl>
          <details className="raw-data"><summary>存储位置</summary><pre>{data.storage_path}</pre></details>
          {(item.error_message || details.error) && <Notice>{item.error_message || details.error}</Notice>}
        </>
      )}
      {error && <Notice>{error}</Notice>}
      <div className="actions">
        {confirm ? <>
          <button className="button-secondary" disabled={busy} onClick={() => setConfirm(false)}>取消</button>
          <button className="button-danger" disabled={busy} onClick={remove}>{busy ? "正在删除…" : "确认删除"}</button>
        </> : <>
          <button className="button-quiet destructive" onClick={() => setConfirm(true)}><Trash />删除文档</button>
          <button className="button-secondary" onClick={onClose}>关闭</button>
        </>}
      </div>
    </Modal>
  );
}

export function DocumentsPage({ gateway, userId, documents, refresh, loading, onBusy, onTask }: Props) {
  const [open, setOpen] = useState(false);
  const [selected, setSelected] = useState(0);
  const [uploaded, setUploaded] = useState<UploadDocumentResponse>();
  const [notification, setNotification] = useState("");
  const current = documents.find((item) => item.doc_id === selected);
  const ready = documents.filter((item) => documentState(item) === "ready");
  const chunks = ready.reduce((sum, item) => sum + (item.chunks ?? 0), 0);
  const last = documents.find((item) => item.doc_id === uploaded?.doc_id);

  async function submit(source: File | string) {
    onBusy(true);
    try {
      const result = await uploadDocument(gateway, userId, source);
      setUploaded(result);
      setNotification("");
      await refresh();
    } finally {
      onBusy(false);
    }
  }
  async function remove() {
    onBusy(true);
    try {
      const result = await deleteDocument(gateway, selected);
      if (result.doc_id === uploaded?.doc_id) setUploaded(undefined);
      setNotification(`文档 #${selected} 已删除，共移除 ${result.deleted_chunks} 个片段和 ${result.deleted_citations} 条引用。`);
      await refresh();
    } finally {
      onBusy(false);
    }
  }
  return (
    <>
      <PageTitle title="文档库" description={userId ?
        `${documents.length === DOCUMENT_LIST_LIMIT ? "最近 " : ""}${documents.length} 份文档 · ${ready.length} 份可检索 · ${formatNumber(chunks)} 个可用片段` : "按用户管理可检索的文档。"}
        action={userId ? <>
          <RefreshButton loading={loading} refresh={refresh} />
          <button className="button-primary" onClick={() => setOpen(true)}><UploadSimple />导入文档</button>
        </> : <a className="button-primary" href="#settings">设置用户<ArrowRight /></a>} />
      {uploaded && <div className="file-info" role="status">
        <span className="truncate">{uploaded.filename} · {last ? <DocumentState item={last} /> : "已提交"}</span>
        <button className="text-link" onClick={() => onTask(uploaded.task_id)}>查看任务<ArrowRight /></button>
      </div>}
      {notification && <p className="file-info" role="status">{notification}</p>}
      {documents.length ? <DocumentTable documents={documents} onOpen={setSelected} /> :
        <div className="empty-state library-empty">
          <FolderOpen size={42} />
          <strong>{!userId ? "请先选择用户" : loading ? "正在读取文档…" : "文档库为空"}</strong>
          <p>{userId ? "导入文件或公开网页，索引完成后可在知识问答中查看引用。" : "在工作台设置中创建用户或切换至已有用户。"}</p>
        </div>}
      {open && <UploadDialog onClose={() => setOpen(false)} onUpload={submit} />}
      {current && <Details item={current} gateway={gateway} onClose={() => setSelected(0)} onDelete={remove} />}
    </>
  );
}
