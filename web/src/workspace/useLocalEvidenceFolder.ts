import { useEffect, useMemo, useState } from "react";
import type { HarnessClient } from "./harnessClient";
import { localFolderStatus, type LocalFolderStatus } from "./harnessLocalFolderTreeApi";

export function useProjectLocalFolder(client: HarnessClient, project: string | undefined, enabled: boolean, version: number) {
  const scope = useMemo(() => ({ client, project, enabled, version }), [client, project, enabled, version]);
  const [verified, setVerified] = useState<{ scope: typeof scope; gate: LocalFolderStatus }>();
  useEffect(() => {
    const { client, enabled, project } = scope;
    if (!project || !enabled) return;
    let checked: AbortController;
    const refresh = () => {
      checked?.abort();
      const request = new AbortController();
      checked = request;
      const signal = AbortSignal.any([request.signal, AbortSignal.timeout(15000)]);
      void localFolderStatus(client, project, signal).then(gate => {
        if (!request.signal.aborted) setVerified({ scope, gate });
      }).catch(() => {
        if (!request.signal.aborted) setVerified(undefined);
      });
    };
    refresh();
    window.addEventListener("focus", refresh);
    return () => { checked?.abort(); window.removeEventListener("focus", refresh); };
  }, [scope]);
  return verified?.scope === scope ? verified.gate : undefined;
}
