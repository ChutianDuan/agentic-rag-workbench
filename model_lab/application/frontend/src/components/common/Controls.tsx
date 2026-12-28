import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Check, Copy, DownloadSimple, UploadSimple, X } from "@phosphor-icons/react";

interface SelectorProps<T extends string> {
  label: string;
  options: ReadonlyArray<readonly [T, string]>;
  value: T;
  onChange: (value: T) => void;
  variant?: "tabs" | "segmented";
}

export function Selector<T extends string>({ label, options, value, onChange, variant = "tabs" }: SelectorProps<T>) {
  return (
    <div className={variant} role="group" aria-label={label}>
      {options.map(([key, text]) => (
        <button key={key} type="button" aria-pressed={value === key} onClick={() => onChange(key)}>
          {text}
        </button>
      ))}
    </div>
  );
}

export function Modal({ title, children, onClose }: { title: string; children: ReactNode; onClose: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return (
    <dialog ref={ref} className="modal" aria-labelledby={titleId} onCancel={onClose}
      onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div className="modal-body">
        <header><h2 id={titleId}>{title}</h2><button type="button" className="icon-button" onClick={onClose} aria-label="关闭"><X size={20} /></button></header>
        {children}
      </div>
    </dialog>
  );
}

export function Notice({ children, onClose }: { children: ReactNode; onClose?: () => void }) {
  return (
    <div role="alert" className="notice">
      <span>{children}</span>
      {onClose && <button className="icon-button" type="button" aria-label="关闭提示" onClick={onClose}><X size={17} /></button>}
    </div>
  );
}

export function CopyButton({ value, label = "复制" }: { value: string; label?: string }) {
  const [state, setState] = useState<"ready" | "done" | "failed">("ready");
  useEffect(() => {
    if (state === "ready") return;
    const timer = window.setTimeout(() => setState("ready"), 2200);
    return () => window.clearTimeout(timer);
  }, [state]);
  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setState("done");
    } catch {
      setState("failed");
    }
  }
  return (
    <button type="button" className="button-quiet" onClick={copy} aria-live="polite">
      {state === "done" ? <Check /> : <Copy />}
      {state === "done" ? "已复制" : state === "failed" ? "请手动复制" : label}
    </button>
  );
}

export function ImportButton({ label, onRead, onError }: {
  label: string;
  onRead: (data: unknown, name: string) => void;
  onError: (message: string) => void;
}) {
  const ref = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  async function read(file?: File) {
    if (!file) return;
    setBusy(true);
    try {
      if (file.size > 32 * 1024 * 1024) throw new Error("文件超过 32 MB，请导入精简后的 JSON 报告。");
      const data: unknown = JSON.parse((await file.text()).replace(/^\uFEFF/, ""));
      onRead(data, file.name);
    } catch (e) {
      onError(e instanceof SyntaxError ? "无法解析 JSON，请检查文件格式。" : e instanceof Error ? e.message : "读取文件失败。");
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <input ref={ref} hidden type="file" accept=".json,application/json" onChange={(e) => {
        void read(e.currentTarget.files?.[0]);
        e.currentTarget.value = "";
      }} />
      <button className="button-secondary" type="button" disabled={busy} onClick={() => ref.current?.click()}>
        <UploadSimple />{busy ? "读取中" : label}
      </button>
    </>
  );
}

type Cell = number | string | undefined | null;

function csvCell(value: Cell) {
  const text = String(value ?? "");
  const safe = typeof value === "string" && /^[\s]*[=+@-]/u.test(text) ? "'" + text : text;
  return '"' + safe.replace(/"/g, '""') + '"';
}

export function ExportCsv({ name, rows }: { name: string; rows: Cell[][] }) {
  function save() {
    const csv = rows.map((row) => row.map(csvCell).join(",")).join("\r\n");
    const url = URL.createObjectURL(new Blob(["\uFEFF", csv], { type: "text/csv;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = name + ".csv";
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  return <button type="button" className="button-quiet" onClick={save}><DownloadSimple />导出 CSV</button>;
}
