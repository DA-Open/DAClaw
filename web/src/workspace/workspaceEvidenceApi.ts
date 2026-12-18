import { convPath, pathId } from "./harnessClient";
import type { HarnessClient } from "./harnessClient";

export type { WorkspaceBinding } from "./harnessDeviceApi";

export type WorkspaceWait = {
  id: string;
  binding_id: string;
  alias: string;
  status: "waiting_local" | "cancelled" | "expired" | "revoked" | "submitted";
  expires_at: string;
  planned?: { id: string; project_id: string };
};

export function resumePlannedWorkspaceWait(client: HarnessClient, wait: WorkspaceWait, signal: AbortSignal) {
  return client.write<WorkspaceWaitReceipt>(
    "/projects/" + pathId(wait.planned!.project_id) + "/local-folder/plans/" + pathId(wait.id) + "/resume",
    "POST", { confirm: true }, undefined, signal,
  );
}

export type WorkspaceWaitReceipt = {
  message_id: string;
  reply_id: string;
  task_id: string | null;
  events_url: string | null;
  workspace_wait: WorkspaceWait;
};

export type WorkspaceEvidenceFragment = {
  path: string;
  file_sha256: string;
  start_line: number;
  end_line: number;
};

type WorkspaceReadSource = {
  snapshot_id: string;
  relative_path: string;
  file_sha256: string;
  total_bytes: number;
  page_ranges: [number, number][];
};

export type WorkspaceSnapshot = (WorkspaceReadSource | {
  snapshot_id: string;
  sources: WorkspaceReadSource[];
}) & { expires_at: string };

export type WorkspaceMessageFields = {
  workspace_wait?: WorkspaceWait;
  workspace_evidence?: WorkspaceEvidenceFragment[];
  workspace_snapshot?: WorkspaceSnapshot;
};

export type WorkspaceCapabilities = {
  workspace_management?: unknown;
  workspace_wait?: unknown;
  workspace_evidence?: unknown;
  workspace_pages?: unknown;
  workspace_multi_source?: unknown;
};

export function workspaceWaitStatus(client: HarnessClient, conversation: string, id: string, signal: AbortSignal) {
  return client.get<WorkspaceWaitReceipt>(waitPath(conversation, id), signal);
}

export function cancelWorkspaceWait(client: HarnessClient, conversation: string, id: string) {
  return client.write<WorkspaceWaitReceipt>(waitPath(conversation, id), "DELETE");
}

function waitPath(conversation: string, id: string) {
  return convPath(conversation) + "/workspace-waits/" + pathId(id);
}
