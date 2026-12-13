import { pathId, type HarnessClient } from "./harnessClient";
import type { LocalFolderProject } from "./harnessDeviceApi";

export type LocalFolderStatus = {
  status: "available" | "unbound" | "disconnected" | "revoked" | "expired" | "root_unavailable" | "root_changed";
  alias: string | null;
  can_reveal?: boolean;
  can_request_renewal?: true;
  remote_project?: true;
  can_request_write?: true;
  can_review_writes?: true;
  can_request_move?: true;
  can_request_recycle?: true;
  can_request_revision?: true;
};

export type RenewalGenerations = { device_generation: number; binding_generation: number };

export type LocalFolderEntry = {
  name: string;
  kind: "directory" | "file";
  previewable: boolean;
  size_bytes: number | null;
};

export type LocalFolderPage = {
  path: string;
  entries: LocalFolderEntry[];
  next_cursor: string | null;
  skipped: number;
  limited: boolean;
};

export type LocalFolderPreview = {
  path: string;
  text: string;
  version: string;
  sha256: string;
  size_bytes: number;
};

export type RecentLocalFolder = LocalFolderProject & { alias: string; opened_at: string };

const treePath = (project: string) => "/projects/" + pathId(project) + "/local-folder";

export function localFolderStatus(client: HarnessClient, project: string, signal: AbortSignal) {
  return client.get<LocalFolderStatus>(treePath(project), signal);
}

export function localFolderRenewal(client: HarnessClient, project: string, signal: AbortSignal) {
  return client.get<RenewalGenerations>(treePath(project) + "/renew", signal);
}

export function renewLocalFolder(
  client: HarnessClient, project: string, generations: RenewalGenerations, idempotencyKey: string, signal: AbortSignal,
) {
  return client.write<{ status: "available" }>(
    treePath(project) + "/renew", "POST", { ...generations, confirm: true }, idempotencyKey, signal,
  );
}

export function localFolderPage(client: HarnessClient, project: string, path: string, signal: AbortSignal, cursor?: string) {
  const query = new URLSearchParams({ path });
  if (cursor) query.set("cursor", cursor);
  return client.get<LocalFolderPage>(treePath(project) + "/entries?" + query, signal);
}

export function localFolderPreview(client: HarnessClient, project: string, path: string, signal: AbortSignal) {
  const query = new URLSearchParams({ path });
  return client.get<LocalFolderPreview>(treePath(project) + "/preview?" + query, signal);
}

export function revealLocalFolder(client: HarnessClient, project: string, signal: AbortSignal) {
  return client.write<{ opened: boolean }>(treePath(project) + "/reveal", "POST", {}, undefined, signal);
}

export function recentLocalFolders(client: HarnessClient, signal: AbortSignal) {
  return client.get<{ items: RecentLocalFolder[] }>("/me/local-folder-projects/recent", signal);
}
