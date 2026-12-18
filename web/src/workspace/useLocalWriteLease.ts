import { useCallback, useSyncExternalStore } from "react";

type Access = { permission: "read_only" | "writable"; expires_at?: string | null };

export function useLocalWriteLease(access?: Access) {
  const expiry = access?.expires_at ? Date.parse(access.expires_at) : undefined;
  const subscribe = useCallback((notify: () => void) => {
    if (expiry === undefined || !Number.isFinite(expiry)) return () => {};
    const timer = window.setTimeout(notify, Math.max(0, expiry - Date.now() + 1));
    return () => window.clearTimeout(timer);
  }, [expiry]);
  const live = useSyncExternalStore(subscribe, () => expiry === undefined || expiry > Date.now());
  return access?.permission === "writable" && live;
}
