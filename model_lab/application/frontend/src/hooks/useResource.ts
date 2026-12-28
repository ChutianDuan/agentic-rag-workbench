import { useCallback, useEffect, useRef, useState } from "react";
import { describeError } from "../app/appState";

/** 同一个请求刷新失败时保留快照。网关、用户或资源 ID 改变时立即隔离旧值。 */
export function useResource<T>(load: () => Promise<T>, interval: number, enabled = true) {
  const [snapshot, setSnapshot] = useState<{ load: typeof load; data: T | null; error: string }>();
  const [loading, setLoading] = useState(false);
  const sequence = useRef(0);
  const refresh = useCallback(async () => {
    const ticket = ++sequence.current;
    setLoading(true);
    try {
      const data = await load();
      if (ticket === sequence.current) setSnapshot({ load, data, error: "" });
    } catch (cause) {
      if (ticket === sequence.current) {
        const error = describeError(cause);
        setSnapshot((last) => ({ load, data: last?.load === load ? last.data : null, error }));
      }
    } finally {
      if (ticket === sequence.current) setLoading(false);
    }
  }, [load]);

  useEffect(() => {
    setLoading(false);
    return () => { sequence.current += 1; };
  }, [load]);

  useEffect(() => {
    if (!enabled) return;
    let stopped = false;
    let timer: number;
    async function tick() {
      await refresh();
      if (!stopped && interval > 0) timer = window.setTimeout(tick, interval);
    }
    void tick();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [enabled, interval, refresh]);

  const current = snapshot?.load === load ? snapshot : null;
  return { data: current?.data ?? null, loading, error: current?.error ?? "", refresh };
}
