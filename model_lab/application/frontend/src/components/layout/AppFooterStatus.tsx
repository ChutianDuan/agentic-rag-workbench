import { useEffect, useRef } from "react";
import { CaretDown, Check, UserPlus } from "@phosphor-icons/react";
import type { UserItem } from "../../types/user";

export interface WorkspaceSwitchProps {
  userId: string;
  users: UserItem[];
  busy: boolean;
  onSelectUser: (user: UserItem) => void;
  closeNav: () => void;
}

export function AppFooterStatus({ userId, users, busy, onSelectUser, closeNav }: WorkspaceSwitchProps) {
  const menu = useRef<HTMLDetailsElement>(null);
  const name = users.find((item) => String(item.id) === userId)?.name || (userId ? "用户 " + userId : "本地工作区");

  useEffect(() => {
    function close(event: Event) {
      if (menu.current && !menu.current.contains(event.target as Node)) menu.current.open = false;
    }
    document.addEventListener("pointerdown", close);
    document.addEventListener("focusin", close);
    return () => {
      document.removeEventListener("pointerdown", close);
      document.removeEventListener("focusin", close);
    };
  }, []);

  function dismiss() {
    if (menu.current) menu.current.open = false;
    closeNav();
  }

  return (
    <details className="workspace-switch" ref={menu}
      onKeyDown={(event) => {
        if (event.key === "Escape" && menu.current?.open) {
          event.stopPropagation();
          menu.current.open = false;
          menu.current.querySelector("summary")?.focus();
        }
      }}>
      <summary title={name} aria-label={"切换用户，当前为" + name}>
        <span className="avatar">{Array.from(name)[0]}</span>
        <strong className="truncate">{name}</strong><CaretDown size={16} weight="bold" />
      </summary>
      <div className="user-menu">
        {users.map((user) => (
          <button key={user.id} type="button" disabled={busy} onClick={() => { onSelectUser(user); dismiss(); }}>
            <span className="truncate">{user.name}</span>
            {String(user.id) === userId && <Check size={16} weight="bold" />}
          </button>
        ))}
        <a href="#settings" onClick={dismiss}><UserPlus size={17} />管理用户</a>
      </div>
    </details>
  );
}
