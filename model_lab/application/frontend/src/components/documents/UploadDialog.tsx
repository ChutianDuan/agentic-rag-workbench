import { useState, type FormEvent } from "react";
import { FileText, UploadSimple } from "@phosphor-icons/react";
import { SUPPORTED_DOCUMENT_RE } from "../../app/appConfig";
import { describeError } from "../../app/appState";
import { Modal, Notice, Selector } from "../common/Controls";
import { formatBytes } from "../../utils/format";

const methods = [["file", "本地文件"], ["web", "网页链接"]] as const;

export function UploadDialog({ onUpload, onClose }: {
  onUpload: (source: File | string) => Promise<void>;
  onClose: () => void;
}) {
  const [method, setMethod] = useState<"file" | "web">("file");
  const [file, setFile] = useState<File>();
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function submit(event: FormEvent) {
    event.preventDefault();
    const source = method === "file" ? file : url.trim();
    if (busy || !source) return;
    if (source instanceof File && (!SUPPORTED_DOCUMENT_RE.test(source.name) || !source.size)) {
      setError("请选择支持的非空文件。");
      return;
    }
    if (typeof source === "string" && !/^https?:\/\//i.test(source)) {
      setError("请输入完整的 HTTP 或 HTTPS 地址。");
      return;
    }
    setBusy(true);
    setError("");
    try {
      await onUpload(source);
      onClose();
    } catch (cause) {
      setError(describeError(cause));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title="导入文档" onClose={onClose}>
      <Selector variant="segmented" options={methods} label="导入来源" value={method}
        onChange={(next) => { if (!busy) { setMethod(next); setError(""); } }} />
      <form className="field-stack" onSubmit={submit}>
        {method === "file" ? (
          <label className="file-drop" onDragOver={(event) => event.preventDefault()}
            onDrop={(event) => { event.preventDefault(); if (!busy) setFile(event.dataTransfer.files[0]); }}>
            <input type="file" aria-label="选择文档" accept=".md,.txt,.json,.csv,.pdf,.docx,.xlsx" disabled={busy}
              onChange={(event) => setFile(event.target.files?.[0])} />
            {file ? <FileText size={34} /> : <UploadSimple size={34} />}
            <strong>{file?.name ?? "拖入一个文件，或点击选择"}</strong>
            <span className="hint">{file ? formatBytes(file.size) : "MD、TXT、JSON、CSV、PDF、DOCX、XLSX"}</span>
          </label>
        ) : (
          <label>网页链接<input required type="url" maxLength={2048} value={url} disabled={busy} placeholder="https://example.com/article"
            onChange={(event) => setUrl(event.target.value)} /></label>
        )}
        <p className="hint">提交后，后台会解析内容、切分片段并生成向量索引。网页仅支持可公开访问的正文。</p>
        {error && <Notice>{error}</Notice>}
        <div className="actions">
          <button type="button" className="button-secondary" onClick={onClose}>{busy ? "在后台处理" : "取消"}</button>
          <button className="button-primary" disabled={busy || (method === "file" ? !file : !url.trim())}>
            {busy ? "提交中…" : "开始导入"}
          </button>
        </div>
      </form>
    </Modal>
  );
}
