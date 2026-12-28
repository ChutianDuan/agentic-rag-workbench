import { useEffect, useRef, useState, type ReactNode } from "react";
import type { AppRoute } from "../../app/router";
import type { HealthSnapshot } from "../../types/api";
import type { WorkspaceSwitchProps } from "./AppFooterStatus";
import { AppHeader } from "./AppHeader";
import { AppSidebar } from "./AppSidebar";

interface Props extends Omit<WorkspaceSwitchProps, "closeNav"> {
  route: AppRoute;
  children: ReactNode;
  health: HealthSnapshot | null;
  checked: boolean;
  refreshing: boolean;
  onRefresh: () => void;
}

export function AppShell({ route, children, onRefresh, health, checked, refreshing, ...workspace }: Props) {
  const [collapsed, setCollapsed] = useState(false);
  const [mobile, setMobile] = useState(() => window.matchMedia("(max-width: 900px)").matches);
  const [open, setOpen] = useState(false);
  const drawer = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const screen = window.matchMedia("(max-width: 900px)");
    function onResize() {
      setMobile(screen.matches);
      setOpen(false);
    }
    screen.addEventListener("change", onResize);
    return () => screen.removeEventListener("change", onResize);
  }, []);

  useEffect(() => {
    if (open && mobile) drawer.current?.showModal();
    else drawer.current?.close();
  }, [open, mobile]);

  useEffect(() => { setOpen(false); }, [route]);

  const sidebar = <AppSidebar {...workspace} route={route} closeNav={() => setOpen(false)} />;
  return (
    <div className={"shell" + (collapsed ? " collapsed" : "")}>
      <button className="skip-link" onClick={() => document.getElementById("main")?.focus()}>跳至主要内容</button>
      {mobile ? (
        <dialog className="nav-drawer" ref={drawer} aria-label="工作台导航" onClose={() => setOpen(false)}
          onClick={(event) => { if (event.target === event.currentTarget) setOpen(false); }}>
          {sidebar}
        </dialog>
      ) : !collapsed && <aside className="app-sidebar">{sidebar}</aside>}
      <div className="app-main">
        <AppHeader route={route} onRefresh={onRefresh} health={health} checked={checked} refreshing={refreshing}
          expanded={mobile ? open : !collapsed}
          onToggle={() => mobile ? setOpen(true) : setCollapsed(!collapsed)} />
        <main id="main" tabIndex={-1}>{children}</main>
      </div>
    </div>
  );
}
