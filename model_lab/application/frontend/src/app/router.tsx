import { useEffect, useState } from "react";
import {
  ChartBar, ChatDots, FileText, GearSix, HardDrives, Pulse, SlidersHorizontal,
} from "@phosphor-icons/react";

export const NAV_ITEMS = [
  { route: "training", group: "模型开发", label: "模型微调", icon: SlidersHorizontal },
  { route: "evaluation", group: "模型开发", label: "测试评估", icon: ChartBar },
  { route: "workspace", group: "应用与部署", label: "知识问答", icon: ChatDots },
  { route: "documents", group: "应用与部署", label: "文档库", icon: FileText },
  { route: "tasks", group: "应用与部署", label: "任务队列", icon: HardDrives },
  { route: "monitor", group: "应用与部署", label: "服务监控", icon: Pulse },
  { route: "settings", group: "工作台", label: "工作台设置", icon: GearSix },
] as const;

export type AppRoute = typeof NAV_ITEMS[number]["route"];

export function pageInfo(hash: string) {
  return NAV_ITEMS.find((item) => item.route === hash.replace(/^#\/?/, "")) ?? NAV_ITEMS[0];
}

export function useHashRoute(): [AppRoute, (route: AppRoute) => void] {
  const [route, setRoute] = useState<AppRoute>(() => pageInfo(window.location.hash).route);
  useEffect(() => {
    function changePage() {
      setRoute(pageInfo(window.location.hash).route);
    }
    window.addEventListener("hashchange", changePage);
    return () => window.removeEventListener("hashchange", changePage);
  }, []);
  useEffect(() => {
    document.title = pageInfo(route).label + " · Model Lab";
    window.scrollTo(0, 0);
  }, [route]);

  return [route, (next) => { window.location.hash = next; }];
}
