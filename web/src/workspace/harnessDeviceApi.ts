import { HarnessError, pathId, type HarnessClient, type Page } from "./harnessClient";

export type Device = {
  id: string;
  name: string;
  project_id: string;
  generation: number;
  expires_at: string;
  status: "active" | "revoked" | "expired";
};

export type WorkspaceBinding = {
  id: string;
  directory_id: string;
  alias: string;
  device_id: string;
  project_id: string;
  generation: number;
  expires_at: string;
  status: "pending" | "active" | "revoked" | "expired";
};

export type TableSync = {
  id: string;
  source_id: string;
  workspace_binding_id: string;
  format: "csv" | "xlsx";
  status: "active" | "conflict" | "revoked" | "expired";
  revision: number;
  current_revision: number | null;
  synced_at: string | null;
  expires_at: string;
};

export type Pairing = {
  pairing_id: string;
  code: string;
  expires_at: string;
};

export const devicesPath = "/me/devices";
export const projectLocalDevice = (projectId: string) => "/projects/" + pathId(projectId) + "/local-device";
export const projectWorkspaces = (projectId: string) => "/projects/" + pathId(projectId) + "/workspaces";
export const projectTableSyncs = (projectId: string) => "/projects/" + pathId(projectId) + "/table-syncs";

// Windows may wait up to 90 seconds for a directory. Leave time for the response.
export function chooseLocalDirectory(client: HarnessClient, path: string, alias: string, deviceId: string | undefined, signal: AbortSignal) {
  return client.write<{ binding: WorkspaceBinding | null }>(path + "/directory", "POST",
    deviceId ? { alias, device_id: deviceId } : { alias }, undefined, AbortSignal.any([signal, AbortSignal.timeout(105000)]));
}

export function loadWorkspaceBindings(client: HarnessClient, projectId: string, signal?: AbortSignal) {
  return client.get<Page<WorkspaceBinding>>(projectWorkspaces(projectId), signal);
}

export function deviceManagementError(problem: unknown) {
  if (problem instanceof HarnessError) {
    if (problem.status === 401) return "登录已失效，请重新登录后查看。";
    if ([403, 404].includes(problem.status)) return "暂时无法访问此项。请检查当前账号、项目授权或部署能力，再刷新列表核对。";
    if (problem.status === 409) return "当前状态或授权代次已变化，请刷新列表，核对后再操作。";
  }
  return problem instanceof Error ? problem.message : "请求未完成，请重试。";
}
