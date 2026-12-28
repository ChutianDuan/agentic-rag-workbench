import { ArrowClockwise, ListDashes } from "@phosphor-icons/react";
import { pageInfo, type AppRoute } from "../../app/router";
import type { HealthSnapshot } from "../../types/api";

interface Props {
  route: AppRoute;
  health: HealthSnapshot | null;
  checked: boolean;
  refreshing: boolean;
  expanded: boolean;
  onToggle: () => void;
  onRefresh: () => void;
}

export function AppHeader({ route, health, checked, refreshing, expanded, onToggle, onRefresh }: Props) {
  const page = pageInfo(route);
  const label = health?.ok ? "网关在线" : health ? "服务异常" : checked ? "网关离线" : "检查连接";
  return (
    <header className="app-header">
      <button type="button" className="icon-button menu-trigger" onClick={onToggle}
        aria-label="切换导航" aria-expanded={expanded}>
        <ListDashes size={23} />
      </button>
      <div className="breadcrumb">
        <span>{page.group}</span><span aria-hidden="true">/</span><strong>{page.label}</strong>
      </div>
      <a className="health-link" href="#monitor" title="查看服务监控">
        <i className={health?.ok ? "dot ok" : health ? "dot warn" : "dot"} />{label}
      </a>
      <button className="icon-button" type="button" onClick={onRefresh} disabled={refreshing}
        aria-label="刷新服务状态" title="刷新服务状态">
        <ArrowClockwise size={22} className={refreshing ? "spin" : ""} />
      </button>
    </header>
  );
}
