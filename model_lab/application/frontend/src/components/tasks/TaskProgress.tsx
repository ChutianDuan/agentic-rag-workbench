import type { TaskStatus } from "../../types/task";

export function TaskProgress({ task }: { task: TaskStatus }) {
  const value = Math.min(100, Math.max(0, Math.round(task.progress)));
  const state = task.state === "SUCCESS" ? ["ok", "已完成"] : task.state === "FAILURE" ? ["error", "失败"] :
    task.state === "PENDING" ? ["", task.meta?.stage === "submission_unconfirmed" ? "待确认" : "等待中"] : ["active", "运行中"];
  return (
    <div className="task-progress">
      <span className="with-dot"><i className={"dot " + state[0]} />{state[1]}</span>
      <progress aria-label="任务进度" className={state[0]} max={100} value={value} />
      <span>{value}%</span>
    </div>
  );
}
