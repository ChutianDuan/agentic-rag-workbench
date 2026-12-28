import { useCallback } from "react";
import { ArrowRight } from "@phosphor-icons/react";
import { useResource } from "../../hooks/useResource";
import type { Gateway } from "../../services/apiClient";
import { getTaskStatus } from "../../services/taskService";
import type { TaskRecord } from "../../types/task";
import { formatDateTime } from "../../utils/format";
import { CopyButton, Modal, Notice } from "../common/Controls";
import { TaskProgress } from "./TaskProgress";

export function TaskDetailPanel({ task, taskId, gateway, onSelect }: {
  task?: TaskRecord;
  taskId: string;
  gateway: Gateway;
  onSelect: (id: string) => void;
}) {
  const detail = useResource(useCallback(() => getTaskStatus(gateway, taskId), [gateway, taskId]), 5000);
  const data = detail.data ?? task;
  const child = data?.meta?.embedding_task_id;
  const missingChild = data?.state === "SUCCESS" && data.meta?.next_stage === "build_embedding_task" && !child;

  return (
    <Modal title="任务详情" onClose={() => onSelect("")}>
      <div className="id-line"><code>{taskId}</code><CopyButton value={taskId} label="复制 ID" /></div>
      {detail.error && <Notice>{detail.error}</Notice>}
      {data && <TaskProgress task={data} />}
      {task && <dl className="values detail-values">
        <div><dt>任务类型</dt><dd>{task.type}</dd></div>
        <div><dt>关联对象</dt><dd>{task.entity_type} #{task.entity_id}</dd></div>
        <div><dt>创建时间</dt><dd>{formatDateTime(task.created_at)}</dd></div>
        <div><dt>最后更新</dt><dd>{formatDateTime(task.updated_at)}</dd></div>
      </dl>}
      {data?.state === "PENDING" && data.meta?.stage === "submission_unconfirmed" &&
        <Notice>队列没有返回投递回执。请按任务 ID 核对 Worker 日志，确认处理结果前请勿重复提交。</Notice>}
      {data?.error && <Notice>{data.error}</Notice>}
      {missingChild && <Notice>解析任务缺少向量构建任务 ID，请检查 Worker 日志。</Notice>}
      {typeof child === "string" && child && <div className="file-info">向量构建任务
        <button className="text-link" onClick={() => onSelect(child)}>查看子任务<ArrowRight /></button>
      </div>}
      {data?.meta && <div className="raw-data"><h3>执行信息</h3><pre>{JSON.stringify(data.meta, null, 2)}</pre></div>}
    </Modal>
  );
}
