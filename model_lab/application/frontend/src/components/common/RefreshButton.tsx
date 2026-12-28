import { ArrowClockwise } from "@phosphor-icons/react";

export function RefreshButton({ loading, refresh, label = "刷新" }: {
  loading: boolean;
  refresh: () => void;
  label?: string;
}) {
  return <button type="button" className="button-secondary" onClick={refresh} disabled={loading}>
    <ArrowClockwise className={loading ? "spin" : ""} />{label}
  </button>;
}
