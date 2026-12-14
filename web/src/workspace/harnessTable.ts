import { HarnessError, pathId, type HarnessClient } from "./harnessClient";

type PreviewFailure = "access" | "timeout" | "service" | "changed" | "pending" | "unavailable";
const messages: Record<PreviewFailure, string> = {
  access: "当前无权读取此表，或该版本已不可用。",
  timeout: "读取超时，请稍后重试。",
  service: "数据预览服务暂时不可用，请稍后重试。",
  changed: "此表已换版，请刷新项目数据后重新选择。",
  pending: "数据预览仍在处理，请稍后重试。",
  unavailable: "暂时无法读取数据，请稍后重试。",
};

export class TablePreviewError extends Error {
  readonly reason: PreviewFailure;
  readonly taskEnded: boolean;
  constructor(reason: PreviewFailure, taskEnded = false) {
    super(messages[reason]);
    this.reason = reason;
    this.taskEnded = taskEnded;
  }
}

export function tablePreviewMessage(problem: unknown): string {
  if (problem instanceof TablePreviewError) return problem.message;
  if (problem instanceof HarnessError) {
    if ([401, 403, 404, 410].includes(problem.status)) return messages.access;
    if ([408, 504].includes(problem.status)) return messages.timeout;
    if (problem.status === 0 || problem.status >= 500) return messages.service;
    if (problem.status === 409) return messages.access;
  }
  if (problem instanceof DOMException && problem.name === "TimeoutError") return messages.timeout;
  return messages.unavailable;
}

export async function loadTablePreview(client: HarnessClient, sourcePath: string, options?: {
  revision?: number; requestKey?: string; rank?: {column: number; descending: boolean};
}): Promise<unknown> {
  const result = await client.write<{ task_id: string; revision?: number }>(
    sourcePath + "/preview", "POST", options?.rank && {...options.rank, expected_revision: options.revision}, options?.requestKey,
  );
  if (options?.revision !== undefined && result.revision !== options.revision) {
    throw new TablePreviewError(result.revision === undefined ? "unavailable" : "changed");
  }
  for (let check = 0; check < 18; check++) {
    const task = await client.get<{ status: string; result_ref?: string; error?: { code?: string } }>("/tasks/" + pathId(result.task_id));
    if (task.status === "succeeded" && task.result_ref) {
      return JSON.parse(await client.artifact("/artifacts/" + pathId(task.result_ref))) as unknown;
    }
    if (task.status === "waiting") throw new TablePreviewError("pending");
    if (task.status === "failed" || task.status === "cancelled") {
      const code = task.error?.code;
      if (code === "deadline_exceeded") throw new TablePreviewError("timeout", true);
      if (code && ["not_found", "forbidden", "unauthenticated", "version_conflict"].includes(code)) {
        throw new TablePreviewError("access", true);
      }
      throw new TablePreviewError("service", true);
    }
    await new Promise(resolve => window.setTimeout(resolve, 700));
  }
  throw new TablePreviewError("timeout");
}
