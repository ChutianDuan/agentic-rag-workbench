import type { HealthSnapshot } from "../../types/api";
import type { ServiceHealthMap, ServiceState } from "../../types/monitor";

const label: Record<keyof ServiceHealthMap, string> = {
  api: "Python API", mysql: "MySQL", redis: "Redis", worker: "Celery Worker", llm: "生成模型", embedding: "嵌入模型",
};
const states: Record<ServiceState, string> = { ok: "正常", warn: "警告", error: "异常", unknown: "未探测" };

export function ServiceHealthPanel({ services, health }: { services?: ServiceHealthMap; health: HealthSnapshot | null }) {
  return (
    <section className="panel service-list">
      <div className="section-heading"><h2>服务状态</h2><a className="text-link" href="#settings">连接设置</a></div>
      {(Object.keys(label) as (keyof ServiceHealthMap)[]).map((name) => {
        const check = name === "api" ? health?.python : name === "mysql" || name === "redis" ? health?.[name] : null;
        const state = services?.[name] ?? (check ? check.ok ? "ok" : "error" : "unknown");
        return (
          <div key={name} className="service">
            <span>{label[name]}</span><span className="with-dot"><i className={"dot " + state} />{states[state]}</span>
          </div>
        );
      })}
    </section>
  );
}
