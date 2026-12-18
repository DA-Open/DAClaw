import { useCallback, useEffect, useRef, useState } from "react";
import type { HarnessClient } from "./harnessClient";
import { connectLocalSession, disconnectLocalSession, getLocalSession, type LocalSession } from "./harnessDeviceApi";

type Operation = "status" | "auto" | "connect" | "disconnect";

export function useHarnessLocalSession(client: HarnessClient, enabled: boolean) {
  const [state, setState] = useState<LocalSession>();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const pending = useRef<AbortController>(undefined);
  const signingOut = useRef(false);

  const run = useCallback(async (operation: Operation) => {
    if (!enabled || signingOut.current || pending.current) return;
    const request = new AbortController();
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(10000)]);
    pending.current = request;
    setBusy(true);
    setFailed(false);
    try {
      let result: LocalSession;
      if (operation === "status") result = await getLocalSession(client, signal);
      else if (operation === "disconnect") result = await disconnectLocalSession(client, signal);
      else result = await connectLocalSession(client, operation === "connect", signal);
      if (!request.signal.aborted) setState(result);
    } catch {
      if (!request.signal.aborted) {
        setState(undefined);
        setFailed(true);
      }
    } finally {
      if (pending.current === request) {
        pending.current = undefined;
        setBusy(false);
      }
    }
  }, [client, enabled]);

  const refresh = useCallback(() => void run("status"), [run]);
  useEffect(() => {
    if (!enabled) return;
    void run("auto");
    window.addEventListener("focus", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      pending.current?.abort();
      pending.current = undefined;
    };
  }, [enabled, run, refresh]);

  const release = async (signOut: () => Promise<void>) => {
    if (signingOut.current) return;
    signingOut.current = true;
    pending.current?.abort();
    pending.current = undefined;
    setState(undefined);
    setBusy(false);
    try {
      if (enabled) {
        await disconnectLocalSession(client, AbortSignal.timeout(4000), true).catch(() => {});
      }
      await signOut();
    } finally {
      signingOut.current = false;
    }
  };

  return {
    state: enabled ? state : undefined, busy, failed, refresh, release,
    connect: () => void run("connect"), disconnect: () => void run("disconnect"),
  };
}

export type LocalSessionControls = ReturnType<typeof useHarnessLocalSession>;
