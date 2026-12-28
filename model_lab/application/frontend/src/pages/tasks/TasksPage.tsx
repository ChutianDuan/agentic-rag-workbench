import { useCallback, useState } from "react";
import { CaretRight, Pause, Play } from "@phosphor-icons/react";
import { Notice, Selector } from "../../components/common/Controls";
import { EmptyState } from "../../components/common/EmptyState";
import { PageTitle } from "../../components/common/PageTitle";
import { RefreshButton } from "../../components/common/RefreshButton";
import { SearchField } from "../../components/common/SearchField";
import { TaskDetailPanel } from "../../components/tasks/TaskDetailPanel";
import { TaskProgress } from "../../components/tasks/TaskProgress";
import { useResource } from "../../hooks/useResource";
import type { Gateway } from "../../services/apiClient";
import { listTasks } from "../../services/taskService";
import { formatDateTime } from "../../utils/format";

const filters = [["all", "全部"], ["active", "未完成"], ["SUCCESS", "已完成"], ["FAILURE", "失败"]] as const;
const names: Record<string, string> = {
  parse_document: "解析文档", build_embedding: "构建向量索引", chat_generate: "生成回答",
  rebuild_lancedb_index: "重建向量索引", ping: "连通性检查",
};
const entities: Record<string, string> = { document: "文档", session: "会话" };

export function TasksPage({ gateway, taskId, onSelect }: {
  gateway: Gateway;
  taskId: string;
  onSelect: (id: string) => void;
}) {
  const [filter, setFilter] = useState<typeof filters[number][0]>("all");
  const [query, setQuery] = useState("");
  const [paused, setPaused] = useState(false);
  const tasks = useResource(useCallback(() => listTasks(gateway), [gateway]), 5000, !paused);
  const data = tasks.data ?? [];
  const matching = data.filter((item) => {
    const state = ["SUCCESS", "FAILURE"].includes(item.state) ? item.state : "active";
    const label = [names[item.type], item.type, item.task_id, item.db_task_id, "#" + item.entity_id].join(" ");
    return (filter === "all" || filter === state) && label.toLowerCase().includes(query.toLowerCase().trim());
  });

  return (
    <>
      <PageTitle title="任务队列" description={"全局最近 50 条任务 · " + (paused ? "列表刷新已暂停" : "每 5 秒刷新")}
        action={<>
          <button type="button" className="button-quiet" onClick={() => setPaused(!paused)}>
            {paused ? <><Play />继续更新</> : <><Pause />暂停更新</>}
          </button>
          <RefreshButton refresh={tasks.refresh} loading={tasks.loading} />
        </>} />
      {tasks.error && <Notice>{tasks.error}</Notice>}
      <div className="table-controls">
        <Selector variant="segmented" options={filters} value={filter} onChange={setFilter} label="任务状态" />
        <SearchField label="搜索任务 ID 或类型" value={query} onChange={setQuery} />
      </div>
      {!!matching.length && <div className="table-wrap data-table task-table">
        <table>
          <thead><tr><th>任务类型</th><th>任务 ID</th><th>关联对象</th><th>状态与进度</th><th>最后更新</th><th aria-label="详情" /></tr></thead>
          <tbody>{matching.map((item) => (
            <tr key={item.task_id} className="interactive-row" onClick={() => onSelect(item.task_id)}>
              <td><button className="item-name">{names[item.type] ?? item.type}<small>#{item.db_task_id}</small></button></td>
              <td><code title={item.task_id}>{item.task_id.slice(0, 8)}</code></td>
              <td>{entities[item.entity_type] ?? item.entity_type} #{item.entity_id}</td>
              <td><TaskProgress task={item} /></td>
              <td>{formatDateTime(item.updated_at)}</td><td><CaretRight size={17} /></td>
            </tr>
          ))}</tbody>
        </table>
      </div>}
      {!matching.length && <EmptyState title={tasks.loading ? "正在读取任务…" : data.length ? "没有匹配的任务" : "暂无任务"}
        description={data.length ? "可切换状态或修改搜索内容。" : "导入文档或发起异步问答后，可在这里追踪进度。"} />}
      <p className="table-note">显示 {matching.length} / {data.length} 条任务</p>
      {taskId && <TaskDetailPanel key={taskId} gateway={gateway} taskId={taskId} onSelect={onSelect}
        task={data.find((item) => item.task_id === taskId)} />}
    </>
  );
}
