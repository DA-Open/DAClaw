import { useEffect, useState } from "react";
import type { HarnessClient } from "./harnessClient";
import { localFolderStatus } from "./harnessLocalFolderTreeApi";

export function useLocalEvidenceFolder(client: HarnessClient, project: string | undefined, enabled: boolean, version: number) {
  const [verified, setVerified] = useState<{ client: HarnessClient; project: string; version: number; available: boolean }>();
  useEffect(() => {
    if (!project || !enabled) return;
    let checked: AbortController;
    const refresh = () => {
      checked?.abort();
      const request = new AbortController();
      checked = request;
      const signal = AbortSignal.any([request.signal, AbortSignal.timeout(15000)]);
      void localFolderStatus(client, project, signal).then(gate => {
        if (!request.signal.aborted) setVerified({ client, project, version, available: gate.status === "available" });
      }).catch(() => {
        if (!request.signal.aborted) setVerified({ client, project, version, available: false });
      });
    };
    refresh();
    window.addEventListener("focus", refresh);
    return () => { checked?.abort(); window.removeEventListener("focus", refresh); };
  }, [client, project, enabled, version]);
  return Boolean(enabled && verified?.available && verified.project === project && verified.client === client && verified.version === version);
}
