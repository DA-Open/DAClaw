import type { FixedJob } from "./HarnessMessageRecovery";
import type { WorkspaceMessageFields } from "./workspaceEvidenceApi";

import { desktopBridge } from "./desktopSession";

const sessionKey = "daraos-harness-session";
let desktopSessionToken = "";

export type BrowserSession = { available: boolean; remembered: boolean; pairing?: boolean; pairing_admin?: boolean };
export type Me = { nickname: string; avatar?: string | null; use_memory: boolean; proactive_paused: boolean; scope_paused: boolean; global_paused: boolean };
export type ModelSettings = { enabled: boolean; configured: boolean; base_url?: string; model?: string; api_key_mask?: string };
export type Memory = { id: string; summary: string; source: string; status: string; updated_at?: string };
export type WatchDeliveryMode = "notify" | "digest" | "silent" | "reply" | "ask";
export type Watch = { id: string; metric: string; goal: string; schedule?: string | null; project_name?: string; paused: boolean; version: number;
  quiet_hours?: [number, number]; delivery_mode?: WatchDeliveryMode };
export type Feishu = { bound: boolean; route_allowed: boolean | null; auto_dispatch: boolean | null; app_credentials_available: boolean | null;
  auto_dispatch_policy?: boolean; scheduler_healthy?: boolean | null; app_credentials_verified?: boolean | null; bot_app_id?: string; local_personal_entry?: boolean };
export type Project = { id: string; name: string; pinned: boolean };
export type Conversation = { id: string; title: string; kind: "ordinary" | "dara" | "project"; project_id?: string; pinned: boolean; unread?: boolean; new_reminders?: number };
export type Source = { id: string; path: string; name?: string; available?: boolean; revision?: number; awaiting_upload?: boolean };
export type TableVersionReceipt = {
  source_id: string; outcome: "created" | "no_change"; replayed: boolean; revision: number; event_id: string; sha256: string;
};
export type ProjectUpload = { file: File; source?: string; request: string; foreground: boolean; revision?: number };
export type UploadedAttachment = { id: string; revision?: number | null };
export type Status = "queued" | "running" | "waiting" | "cancelling" | "cancelled" | "failed" | "succeeded" | "unavailable" | "waiting_local" | "expired" | "revoked";
export type MessageInput = { id: string; name: string; media: "table" | "image"; revision?: number };
export type SearchTrace = {
  phase: "searching" | "reading" | "summarizing" | "complete" | "failed";
  queries: string[];
  sources: { url: string; title: string; status: "found" | "reading" | "read" | "snapshot" | "failed" }[];
};
export type Message = WorkspaceMessageFields & {
  search_trace?: SearchTrace;
  workbook_formula?: { source_id: string; revision: number; version_event: string };
  fixed_job?: FixedJob;
  inputs?: MessageInput[];
  reused_from_message_id?: string;
  id: string; position: number; version: number; kind: "user" | "assistant" | "reminder";
  status?: Status; text?: string; task_id?: string; reply_to?: string; result_ref?: string; workflow_id?: string;
  failure_code?: "verification_failed" | "model_error" | "budget_exhausted";
  mode?: "text" | "transform" | "analysis";
  channel?: "feishu";
  notice?: { kind?: string; summary?: string; title?: string; topic?: string; status?: string; delivery?: { channel: string; status: string } };
  full_text_url?: string; preview_truncated?: boolean;
  progress?: { label: string; status: "running" | "succeeded" | "failed" | "unknown" | "needs_approval" };
  queue_position?: number; reaction?: string | null; quote?: { kind: "user" | "assistant" | "reminder"; id: string; text: string };
};
export type Page<T> = { items: T[]; before?: string | null };
export type Timeline = Page<Message> & { after?: string; reset?: boolean; anchor_id?: string };
export type Artifact = { id: string; kind: "chart" | "report" | "result"; media_type: string; url: string; verified_html_hash?: string };
export type Flow = {
  id: string; phase: string; transform_status: Status; analysis_status?: Status; error?: string;
  transform_error?: {code: string; message: string}; analysis_error?: {code: string; message: string};
  source_id?: string; attachment_id?: string; transform_task_id: string; analysis_task_id?: string; analysis_goal?: string;
};

export function sessionToken() {
  if (desktopBridge?.credentialIsolation) return desktopSessionToken;
  try { return sessionStorage.getItem(sessionKey) ?? ""; } catch { return ""; }
}

export function rememberSession(token: string) {
  if (desktopBridge?.credentialIsolation) {
    desktopSessionToken = token;
    return;
  }
  try {
    if (token) sessionStorage.setItem(sessionKey, token);
    else sessionStorage.removeItem(sessionKey);
  } catch { /* The authenticated tab can continue in memory. */ }
}

export function openConversationWindow(conversationId: string, token = sessionToken()) {
  if (!/^[A-Za-z0-9_-]+$/.test(conversationId)) throw new Error("无法打开这条对话。");
  const url = new URL("/chat/" + pathId(conversationId), window.location.origin);
  const child = window.open("about:blank", "_blank", "popup");
  if (!child) throw new Error("浏览器拦截了新窗口。");
  try {
    // Start with a same-origin blank document and sever the opener before navigation.
    child.opener = null;
    if (token && !desktopBridge?.credentialIsolation) child.sessionStorage.setItem(sessionKey, token);
    child.location.replace(url.href);
  } catch {
    child.close();
    throw new Error("无法在新窗口建立当前账号会话。");
  }
}

export class HarnessError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

const prefix = "/api/harness";
export const key = () => crypto.randomUUID();
export const pathId = (id: string) => encodeURIComponent(id);
export const convPath = (id: string) => "/conversations/" + pathId(id);

function requestFailure(problem: unknown, signal: AbortSignal): never {
  if (signal.aborted) {
    if (signal.reason instanceof DOMException && signal.reason.name === "TimeoutError") {
      throw new HarnessError(408, "请求超时，请检查连接后重试。");
    }
    throw signal.reason;
  }
  if (problem instanceof TypeError) throw new HarnessError(0, "暂时无法连接服务。请稍后重试。");
  throw problem;
}

export class HarnessClient {
  private readonly token: string;

  constructor(token: string) {
    this.token = token;
  }

  openConversationWindow(conversationId: string) {
    openConversationWindow(conversationId, this.token);
  }

  private async request(path: string, init: RequestInit = {}) {
    const signal = init.signal ?? AbortSignal.timeout(60000);
    const headers = new Headers(init.headers);
    if (this.token) headers.set("Authorization", "Bearer " + this.token);
    let response: Response;
    try {
      response = await fetch(prefix + path, { ...init, signal, headers, cache: "no-store", redirect: "error" });
    } catch (problem) {
      return requestFailure(problem, signal);
    }
    if (!response.ok) {
      const data = await response.json().catch(problem => signal.aborted ? requestFailure(problem, signal) : null) as
        { message?: string; error?: { message?: string } } | null;
      const fallback = response.status === 401 ? "访问令牌无效或已失效。" : `服务请求失败（${response.status}）。`;
      throw new HarnessError(response.status, data?.error?.message || data?.message || fallback);
    }
    return response;
  }

  private async json<T>(path: string, init: RequestInit) {
    const signal = init.signal ?? AbortSignal.timeout(60000);
    const response = await this.request(path, { ...init, signal });
    if (!response.headers.get("Content-Type")?.toLowerCase().includes("application/json")) {
      throw new HarnessError(502, "服务返回了意外格式，请检查接口连接后重试。");
    }
    try { return await response.json() as T; }
    catch (problem) {
      if (signal.aborted || problem instanceof TypeError) return requestFailure(problem, signal);
      throw new HarnessError(502, "服务响应不完整，请稍后重试。");
    }
  }

  async get<T>(path: string, signal?: AbortSignal): Promise<T> {
    const timeout = AbortSignal.timeout(30000);
    return this.json<T>(path, { signal: signal ? AbortSignal.any([signal, timeout]) : timeout });
  }

  async write<T>(path: string, method: "POST" | "PUT" | "PATCH" | "DELETE", data?: object, idempotency?: string,
                 signal?: AbortSignal): Promise<T> {
    const headers = new Headers();
    if (data) headers.set("Content-Type", "application/json");
    if (idempotency) headers.set("Idempotency-Key", idempotency);
    return this.json<T>(path, { method, headers, body: data ? JSON.stringify(data) : undefined, signal });
  }

  async feishuLogin(signal?: AbortSignal) {
    const timeout = AbortSignal.timeout(4000);
    return this.json<{ enabled: boolean; remembered?: boolean; desktop?: boolean; site?: string; shared?: boolean }>("/auth/feishu/session", {
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    });
  }

  async browserSession(signal?: AbortSignal): Promise<BrowserSession> {
    const timeout = AbortSignal.timeout(2500);
    return this.json<BrowserSession>("/me/browser-session", { signal: signal ? AbortSignal.any([signal, timeout]) : timeout });
  }

  async clearBrowserSession(): Promise<void> {
    try {
      await this.json<BrowserSession>("/me/browser-session", { method: "DELETE", signal: AbortSignal.timeout(4000) });
    } catch (problem) {
      if (!(problem instanceof HarnessError) || ![401, 404, 405].includes(problem.status)) throw problem;
    }
  }

  async formulaCopy(path: string, request: object) {
    const response = await this.request(path + "/copy", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(request),
    });
    if (!response.headers.get("Content-Type")?.startsWith("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")) {
      throw new HarnessError(502, "未收到有效的 Excel 副本。");
    }
    return response.blob();
  }

  async researchFile(rows: Record<string, unknown>[], format: string) {
    return (await this.request("/research/export", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ rows, format }),
    })).blob();
  }

  async archivedResearchFile(id: string, format: string, sha256: string) {
    if (!/^research_[a-f0-9]{40}$/.test(id) || !["jsonl", "csv", "xlsx", "parquet"].includes(format) || !/^[a-f0-9]{64}$/.test(sha256)) {
      throw new Error("此历史文件没有可信的归档凭据。");
    }
    const response = await this.request("/research/runs/" + pathId(id) + "/files/" + format);
    const bytes = await response.arrayBuffer();
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    const hash = Array.from(digest, value => value.toString(16).padStart(2, "0")).join("");
    if (hash !== sha256 || response.headers.get("X-Content-Hash") !== "sha256:" + hash) {
      throw new Error("归档文件校验失败，请重新读取。");
    }
    return new Blob([bytes], { type: "application/octet-stream" });
  }

  async upload(id: string, file: File, idempotency: string, foreground = false): Promise<UploadedAttachment> {
    const query = new URLSearchParams({ filename: file.name });
    const headers = { "Content-Type": "application/octet-stream", "Idempotency-Key": idempotency };
    return this.json<UploadedAttachment>((foreground ? "/foreground" : "") + convPath(id) + "/attachments?" + query, {
      method: "POST", headers, body: file, signal: AbortSignal.timeout(300000),
    });
  }

  async uploadProjectFile(project: string, upload: ProjectUpload): Promise<TableVersionReceipt | undefined> {
    const { file, source, request, foreground, revision } = upload;
    const prefix = foreground ? "/foreground" : "";
    const path = prefix + "/projects/" + pathId(project) + (source ? "/sources/" + pathId(source) + "/versions"
      : "/uploads?" + new URLSearchParams({filename: file.name}));
    const headers = new Headers({"Content-Type": "application/octet-stream", "Idempotency-Key": request});
    if (foreground && source) {
      if (revision === undefined || !Number.isSafeInteger(revision) || revision < 1) throw new Error("请核对当前版本后重新选择文件。");
      headers.set("Expected-Revision", String(revision));
    }
    const input = { method: source ? "PUT" : "POST", headers, body: file, signal: AbortSignal.timeout(300000) };
    if (foreground && source) return this.json<TableVersionReceipt>(path, input);
    await this.request(path, input);
    return undefined;
  }

  async messageArtifact(path: string) {
    if (!/^\/conversations\/[A-Za-z0-9_-]+\/messages\/[A-Za-z0-9_-]+:assistant\/artifacts\/[A-Za-z0-9_-]+\/view$/.test(path)) {
      throw new Error("此产物缺少消息授权地址。");
    }
    const response = await this.request(path);
    const bytes = await response.arrayBuffer();
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    const hash = "sha256:" + Array.from(digest, byte => byte.toString(16).padStart(2, "0")).join("");
    if (response.headers.get("X-Content-Hash") !== hash) throw new Error("内容校验失败，请重新读取。");
    return { value: new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes), hash };
  }

  async artifact(path: string): Promise<string> {
    if (/^\/artifacts\/[A-Za-z0-9_-]+$/.test(path)) return (await this.request(path)).text();
    return (await this.messageArtifact(path)).value;
  }

  async exportConversation(conversationId: string): Promise<string> {
    return (await this.request(convPath(conversationId) + "/export")).text();
  }
}
