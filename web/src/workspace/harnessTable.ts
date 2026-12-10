import { pathId, type HarnessClient } from "./harnessClient";

export async function loadTablePreview(client: HarnessClient, sourcePath: string): Promise<unknown> {
  const result = await client.write<{ task_id: string }>(sourcePath + "/preview", "POST");
  for (let check = 0; check < 18; check++) {
    const task = await client.get<{ status: string; result_ref?: string; error?: { message?: string } }>("/tasks/" + pathId(result.task_id));
    if (task.status === "succeeded" && task.result_ref) {
      return JSON.parse(await client.artifact("/artifacts/" + pathId(task.result_ref))) as unknown;
    }
    if (["failed", "cancelled", "waiting"].includes(task.status)) {
      throw new Error(task.error?.message || "表预览未完成。");
    }
    await new Promise(resolve => window.setTimeout(resolve, 700));
  }
  throw new Error("表预览还在运行，可稍后刷新。");
}
