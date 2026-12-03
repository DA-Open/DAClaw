const API = "/api/harness";

export type Task = {
  task_id: string;
  status: "queued" | "running" | "cancelling" | "waiting" | "succeeded" | "failed" | "cancelled";
  version: number;
  conversation_id: string | null;
  wait_condition?: "approval" | "input" | "reconciliation";
  result_ref?: string;
  error?: { message: string; code: string };
  pending_approvals?: { action_id: string; tool: string; request_hash: string; args_ref: string }[];
  unsettled_actions?: { action_id: string; tool: string; status: string; needs_manual_confirmation: boolean }[];
};

export type Runtime = {
  scope_id: string;
  actor_id: string;
  scope_paused: boolean;
  global_paused: boolean;
  scheduler: { at: string; error: string | null } | null;
  disk_free_bytes: number | null;
  subscriptions: { id: string; state: string; last_check: string | null; reason: string | null; paused: boolean }[];
};

export type WatchSelection = { query_index: number; column: string };
export type AnalysisWatch = WatchSelection & { min_relative_change: number };
export type WatchCandidate = {
  query_index: number;
  sql: string;
  monitorable: boolean;
  numeric_columns: string[];
};
export type Suggestion = {
  id: string;
  text: string;
  evidence: { task_id: string; created_at: string; question: string }[];
  draft: { watch: AnalysisWatch | null; schedule: string | null };
  watch_candidates: WatchCandidate[];
};

export function identityKey(prefix: string, taskId?: string) {
  return taskId ? `${prefix}:cursor:${taskId}` : `${prefix}:task`;
}

export const conversationKey = (prefix: string) => `${prefix}:conversation`;

function conversationId(): string {
  return `conv_${randomHex()}`;
}

export function startConversation(prefix: string) {
  const id = conversationId();
  sessionStorage.setItem(conversationKey(prefix), id);
  return id;
}

export class HarnessApi {
  private readonly abort = new AbortController();
  private readonly token: string;

  constructor(token: string) {
    this.token = token;
  }

  get signal() {
    return this.abort.signal;
  }

  close() {
    this.abort.abort();
  }

  private async request(path: string, init: RequestInit = {}) {
    const headers = new Headers(init.headers);
    headers.set("Authorization", `Bearer ${this.token}`);
    const signal = init.signal ? AbortSignal.any([init.signal, this.signal]) : this.signal;
    const response = await fetch(API + path, { ...init, headers, signal, cache: "no-store", redirect: "error" });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.message || `请求失败（${response.status}）`);
    }
    return response;
  }

  async get<T>(path: string, signal?: AbortSignal): Promise<T> {
    return (await this.request(path, { signal })).json();
  }

  async text(path: string, signal?: AbortSignal): Promise<string> {
    return (await this.request(path, { signal })).text();
  }

  async send<T>(path: string, method: string, body?: unknown, key?: string): Promise<T> {
    const headers = new Headers();
    if (body !== undefined) headers.set("Content-Type", "application/json");
    if (key) headers.set("Idempotency-Key", key);
    return (await this.request(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) })).json();
  }

  async upload(source: string, file: File, key: string): Promise<{ revision: number; version_path: string }> {
    return (await this.request(`/datasets/versions?source_path=${encodeURIComponent(source)}`, {
      method: "PUT", headers: { "Idempotency-Key": key, "Content-Type": "application/octet-stream" }, body: file,
    })).json();
  }

  async events(taskId: string, cursor: string | null, signal: AbortSignal,
               onProgress: (id: string, payload: Record<string, unknown>) => void): Promise<void> {
    const headers = new Headers({ Accept: "text/event-stream" });
    if (cursor) headers.set("Last-Event-ID", cursor);
    const response = await this.request(`/tasks/${encodeURIComponent(taskId)}/events`, { headers, signal });
    if (!response.body) throw new Error("事件流不可用");
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let pending = "";
    try {
      while (!signal.aborted) {
        const { value, done } = await reader.read();
        if (done) throw new Error("事件流已断开，正在重连");
        pending += decoder.decode(value, { stream: true });
        let separator = /\r?\n\r?\n/.exec(pending);
        while (separator) {
          const block = pending.slice(0, separator.index);
          pending = pending.slice(separator.index + separator[0].length);
          const lines = block.split(/\r?\n/);
          const event = lines.find((line) => line.startsWith("event:"))?.slice(6).trim();
          const id = lines.find((line) => line.startsWith("id:"))?.slice(3).trim();
          if (event === "final") return;
          if (event === "progress" && id && /^\d+$/.test(id)) {
            const data = lines.filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trimStart());
            onProgress(id, JSON.parse(data.join("\n")));
          }
          separator = /\r?\n\r?\n/.exec(pending);
        }
      }
    } finally {
      await reader.cancel().catch(() => undefined);
      reader.releaseLock();
    }
  }
}

function randomHex(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export function idempotencyKey(): string {
  return randomHex();
}

export function pendingSubmission(prefix: string, body: unknown) {
  const storageKey = `${prefix}:pending`;
  const serialized = JSON.stringify(body);
  const previous = JSON.parse(sessionStorage.getItem(storageKey) || "null") as { body: string; key: string } | null;
  const key = previous?.body === serialized ? previous.key : idempotencyKey();
  sessionStorage.setItem(storageKey, JSON.stringify({ body: serialized, key }));
  return { key, clear: () => sessionStorage.removeItem(storageKey) };
}

export function clearIdentity(prefix: string) {
  for (const key of Object.keys(sessionStorage)) {
    if (key.startsWith(prefix + ":")) sessionStorage.removeItem(key);
  }
}
