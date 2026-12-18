import { pathId, type HarnessClient } from "./harnessClient";

export type LocalWritePermission = {
  enabled: true;
  permission: "read_only" | "writable";
  expires_at: string | null;
};

export type LocalWriteIntent =
  | { kind: "create_text"; path: string; text: string }
  | { kind: "replace_text"; path: string; expected_version: string; text: string }
  | { kind: "mkdir"; path: string }
  | { kind: "undo"; previous_id: string };

export type LocalWriteReceipt = {
  idempotency_key: string;
  status: "applied" | "conflict" | "rejected" | "unknown";
  path: string | null;
  target: string | null;
  version: string | null;
  reason: string | null;
};

const base = (project: string) => "/projects/" + pathId(project) + "/local-folder/writes";

export function localWritePermission(client: HarnessClient, project: string, signal: AbortSignal) {
  return client.get<LocalWritePermission>(base(project), signal);
}

export function changeLocalWritePermission(
  client: HarnessClient, project: string, enable: boolean, signal: AbortSignal,
) {
  return client.write<LocalWritePermission>(base(project) + "/access", enable ? "POST" : "DELETE",
    enable ? { confirm: true } : undefined, undefined, signal);
}

export function executeLocalWrite(
  client: HarnessClient, project: string, intent: LocalWriteIntent, key: string, signal: AbortSignal,
) {
  return client.write<LocalWriteReceipt>(base(project) + "/operations", "POST", { ...intent, confirm: true }, key, signal);
}

export function localWriteReceipt(
  client: HarnessClient, project: string, key: string, signal: AbortSignal, generation?: number,
) {
  const suffix = generation === undefined ? "" : "?generation=" + generation;
  return client.get<LocalWriteReceipt>(base(project) + "/operations/" + pathId(key) + suffix, signal);
}
