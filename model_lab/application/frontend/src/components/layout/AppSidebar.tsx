import { X } from "@phosphor-icons/react";
import { NAV_ITEMS, type AppRoute } from "../../app/router";
import { AppFooterStatus, type WorkspaceSwitchProps } from "./AppFooterStatus";

export function AppSidebar({ route, ...workspace }: WorkspaceSwitchProps & { route: AppRoute }) {
  const link = ({ route: name, label, icon: Icon }: typeof NAV_ITEMS[number]) => (
    <a className="nav-item" href={"#" + name} key={name} onClick={workspace.closeNav}
      aria-current={route === name ? "page" : undefined}>
      <Icon size={22} /><span>{label}</span>
    </a>
  );
  return (
    <div className="sidebar-body">
      <div className="sidebar-top">
        <a href="#training" className="brand" onClick={workspace.closeNav}>
          <img src="/mark.svg" width="32" height="32" alt="" />Model Lab
        </a>
        <button className="icon-button mobile-only" onClick={workspace.closeNav} aria-label="关闭导航"><X /></button>
      </div>
      <nav aria-label="主导航">
        {["模型开发", "应用与部署"].map((group) => (
          <section className="nav-group" key={group} aria-label={group}>
            <h2>{group}</h2>
            {NAV_ITEMS.filter((item) => item.group === group).map(link)}
          </section>
        ))}
      </nav>
      <div className="sidebar-bottom">
        {NAV_ITEMS.filter((item) => item.route === "settings").map(link)}
        <AppFooterStatus {...workspace} />
      </div>
    </div>
  );
}
