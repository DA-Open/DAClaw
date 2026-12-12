import { useCallback, useEffect, useRef, useState } from "react";
import { emptyChatStore, readLegacyChats } from "./chatState";
import type { ChatStore } from "./chatState";
import { accountIds, identitySummary } from "./demoAccounts";
import type { AccountId, IdentityDirectory, IdentitySummary } from "./demoAccounts";

type Change = (store: ChatStore) => ChatStore;
type Snapshot = { revision: number; store: ChatStore };
type View = { store: ChatStore; ready: boolean; saveFailed: boolean; pendingCount: number };

const dbName = "daraos-chat";
const table = "workspace";
const identitiesTable = "identities";
const identitiesChannel = `${dbName}:identities`;
const chatKey = (id: AccountId) => id === "primary" ? "current" : `account:${id}`;

function openDatabase() {
  return new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(dbName, 2);
    request.onupgradeneeded = event => {
      const transaction = request.transaction!;
      if (event.oldVersion === 0) request.result.createObjectStore(table);
      const identities = request.result.createObjectStore(identitiesTable);
      const workspace = transaction.objectStore(table);
      for (const id of accountIds) {
        const previous = workspace.get(chatKey(id));
        previous.onsuccess = () => {
          const snapshot = previous.result as Snapshot | undefined;
          if (id === "primary" || snapshot) identities.put(identitySummary(id, snapshot?.store.profile), id);
        };
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

async function transaction(account: AccountId, changes: Change[], legacy: ChatStore): Promise<Snapshot> {
  const db = await openDatabase();
  try {
    return await new Promise((resolve, reject) => {
      const tx = db.transaction(changes.length ? [table, identitiesTable] : table, changes.length ? "readwrite" : "readonly");
      const records = tx.objectStore(table);
      const recordKey = chatKey(account);
      const request = records.get(recordKey);
      let snapshot: Snapshot;
      let operationError: unknown;
      request.onsuccess = () => {
        try {
          const current: Snapshot = request.result ?? { revision: 0, store: legacy };
          snapshot = changes.length
            ? { revision: current.revision + 1, store: changes.reduce((store, change) => change(store), current.store) }
            : current;
          if (changes.length) {
            records.put(snapshot, recordKey);
            const before = current.store.profile;
            const after = snapshot.store.profile;
            if (after && (after.name !== before?.name || after.avatar !== before?.avatar)) {
              tx.objectStore(identitiesTable).put(identitySummary(account, after), account);
            }
          }
        } catch (error) {
          operationError = error;
          tx.abort();
        }
      };
      tx.oncomplete = () => resolve(snapshot);
      tx.onabort = () => reject(operationError ?? tx.error ?? new Error("Chat storage was aborted."));
    });
  } finally {
    db.close();
  }
}

function connect(accountId: AccountId, setView: (view: View) => void) {
  const recordKey = chatKey(accountId);
  const legacy = accountId === "primary" ? readLegacyChats() : emptyChatStore();
  let saved = { revision: 0, store: legacy };
  const pending: Change[] = [];
  let saving = false;
  let ready = false;
  let saveFailed = false;
  let needsSync = false;
  let closed = false;
  const channel = typeof BroadcastChannel === "undefined" ? null : new BroadcastChannel(`${dbName}:${recordKey}`);
  const directoryChannel = typeof BroadcastChannel === "undefined" ? null : new BroadcastChannel(identitiesChannel);

  function publish() {
    if (!closed) setView({ store: pending.reduce((store, change) => change(store), saved.store), ready, saveFailed, pendingCount: pending.length });
  }

  async function sync() {
    if (saving) {
      needsSync = true;
      return;
    }
    try {
      const current = await transaction(accountId, [], legacy);
      if (saving) {
        needsSync = true;
      } else if (!ready || current.revision > saved.revision) {
        if (current.revision >= saved.revision) saved = current;
        ready = true;
        publish();
      }
    } catch {
      if (!ready) {
        ready = true;
        publish();
      }
    }
  }

  async function flush() {
    if (saving || !pending.length) return;
    saving = true;
    try {
      while (pending.length) {
        // Apply only this tab's queued changes to the latest record inside one read/write transaction.
        const batch = pending.slice();
        const before = saved.store.profile;
        saved = await transaction(accountId, batch, legacy);
        pending.splice(0, batch.length);
        ready = true;
        saveFailed = false;
        publish();
        if (!closed) {
          channel?.postMessage(saved.revision);
          const after = saved.store.profile;
          if (after && (after.name !== before?.name || after.avatar !== before?.avatar)) directoryChannel?.postMessage(accountId);
        }
      }
    } catch {
      saveFailed = true;
      publish();
    } finally {
      saving = false;
      if (needsSync) {
        needsSync = false;
        void sync();
      }
    }
  }

  if (channel) channel.onmessage = () => { void sync(); };
  window.addEventListener("focus", sync);
  void sync();

  return {
    update(change: Change) {
      pending.push(change);
      publish();
      void flush();
    },
    retry() { void flush(); },
    close() {
      closed = true;
      channel?.close();
      directoryChannel?.close();
      window.removeEventListener("focus", sync);
    },
  };
}

export function useChatStore(accountId: AccountId) {
  const [view, setView] = useState<View>(() => ({ store: emptyChatStore(), ready: false, saveFailed: false, pendingCount: 0 }));
  const client = useRef<ReturnType<typeof connect> | null>(null);

  useEffect(() => {
    const connection = connect(accountId, setView);
    client.current = connection;
    return () => {
      client.current = null;
      connection.close();
    };
  }, [accountId]);

  const update = useCallback((change: Change) => client.current?.update(change), []);
  const retry = useCallback(() => client.current?.retry(), []);
  return { ...view, update, retry };
}

async function readIdentities(): Promise<IdentityDirectory> {
  const db = await openDatabase();
  try {
    return await new Promise((resolve, reject) => {
      const tx = db.transaction(identitiesTable, "readonly");
      const table = tx.objectStore(identitiesTable);
      const requests = accountIds.map(id => table.get(id));
      tx.oncomplete = () => resolve(Object.fromEntries(accountIds.flatMap((id, index) => {
        const summary: IdentitySummary | undefined = requests[index].result;
        return summary ? [[id, summary]] : [];
      })));
      tx.onabort = () => reject(tx.error);
    });
  } finally { db.close(); }
}

async function addIdentity(id: AccountId) {
  const db = await openDatabase();
  try {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction(identitiesTable, "readwrite");
      const table = tx.objectStore(identitiesTable);
      const current = table.getKey(id);
      current.onsuccess = () => { if (current.result === undefined) table.put(identitySummary(id), id); };
      tx.oncomplete = () => resolve();
      tx.onabort = () => reject(tx.error);
    });
  } finally { db.close(); }
}

export function useAccountDirectory() {
  const [identities, setIdentities] = useState<IdentityDirectory>(() => ({ primary: identitySummary("primary") }));
  const channel = useRef<BroadcastChannel | null>(null);
  const generation = useRef({ request: 0 });
  const refresh = useCallback(async () => {
    const request = ++generation.current.request;
    try {
      const latest = await readIdentities();
      if (request === generation.current.request) setIdentities(latest);
    } catch { /* Keep the current identity list when the browser denies storage. */ }
  }, []);
  useEffect(() => {
    const requests = generation.current;
    channel.current = typeof BroadcastChannel === "undefined" ? null : new BroadcastChannel(identitiesChannel);
    if (channel.current) channel.current.onmessage = () => { void refresh(); };
    window.addEventListener("focus", refresh);
    const initial = window.setTimeout(refresh, 0);
    return () => {
      window.clearTimeout(initial);
      requests.request++;
      channel.current?.close();
      channel.current = null;
      window.removeEventListener("focus", refresh);
    };
  }, [refresh]);
  const add = useCallback(async (id: AccountId) => {
    await addIdentity(id);
    await refresh();
    channel.current?.postMessage(id);
  }, [refresh]);
  return { identities, add };
}
