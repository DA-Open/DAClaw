import { useEffect, useState } from "react";
import type { HarnessClient } from "./harnessClient";
import { recentLocalFolders, type RecentLocalFolder } from "./harnessLocalFolderTreeApi";

export function useRecentLocalFolders(client: HarnessClient, enabled: boolean, revision: number) {
  const [items, setItems] = useState<RecentLocalFolder[]>([]);
  useEffect(() => {
    if (!enabled) return;
    let pending: AbortController | undefined;
    const refresh = () => {
      pending?.abort();
      const request = new AbortController();
      pending = request;
      void recentLocalFolders(client, request.signal).then(result => {
        if (!request.signal.aborted) setItems(result.items);
      }).catch(() => { if (!request.signal.aborted) setItems([]); });
    };
    refresh();
    window.addEventListener("focus", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      pending?.abort();
    };
  }, [client, enabled, revision]);
  return enabled ? items : [];
}
