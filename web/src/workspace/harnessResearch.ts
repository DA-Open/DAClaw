import { convPath, key, pathId, type Conversation, type HarnessClient, type Message, type Timeline } from "./harnessClient";
import type { DASynthesizeResponse } from "../lib/api";

type Kind = "text2sql" | "qa" | "instruction" | "s3eval";
export type ResearchSource = { id: string; project: string; name: string };
export type ResearchFile = { file: string; format: string; n_rows: number; sha256?: string; download_url?: string };
export type ResearchResult = Omit<DASynthesizeResponse, "files"> & { artifact?: string; evalDifficulty?: string; archive_id?: string;
  files?: ResearchFile[]; origin?: { conversation_id: string; message_id: string }; legacy_original?: boolean;
  preview_limited?: boolean; export_errors?: Record<string, string> };
export type SavedResearch = { id: string; created_at: string; label: string; status: "pending" | "ready" | "failed" | "unavailable";
  producer: "sql_exec" | "dialogue"; mode: "training" | "table"; style: Kind | null; n_rows?: number | null;
  files?: ResearchFile[]; preview?: Record<string, unknown>[]; columns?: string[]; preview_limited?: boolean;
  export_errors?: Record<string, string>; origin?: ResearchResult["origin"] | null; error?: string | null };
type Options = { mode: "training" | "table"; style: Kind; sql: string; spec: string; count: number;
  formats: string[]; extra: string; source?: ResearchSource };
export type ResearchProgress = "sql" | "submitting" | "queued" | "running" | "reading";

const columns = { text2sql: "question, sql, difficulty", qa: "question, answer", instruction: "instruction, input, output" };
export const researchBase = "/research/runs";
export const researchPath = (id: string) => researchBase + "/" + pathId(id);

function parseRows(text: string, count: number, required: string[] = []): Record<string, unknown>[] {
  let parsed: unknown;
  try { parsed = JSON.parse(text.trim().replace(/<!--\s*da-ref\s*:[\s\S]*?-->\s*$/g, "").trim().replace(/^\x60{3}(?:json)?\s*|\s*\x60{3}$/gi, "")); }
  catch { throw new Error("模型回复未形成有效 JSON。可在「科研数据合成」对话中查看原文。"); }
  if (!Array.isArray(parsed) || parsed.length !== count ||
      parsed.some(row => !row || typeof row !== "object" || Array.isArray(row) || !Object.keys(row).length || required.some(k => !(k in row))))
    throw new Error("模型返回的行数或字段与要求不符。请查看合成对话。");
  return parsed;
}

export async function restoreLegacyResearchResult(client: HarnessClient, saved: ResearchResult): Promise<ResearchResult> {
  if (!saved.artifact || !saved.n_rows) {
    throw new Error("这个浏览器旧记录没有留存原始结果。可以保留记录信息，无法还原原版数据或文件。");
  }
  const required = saved.mode === "training" && saved.style && saved.style in columns
    ? columns[saved.style as keyof typeof columns].split(", ") : [];
  const rows = parseRows(await client.artifact(saved.artifact), saved.n_rows, required);
  return { ...saved, files: [], legacy_original: true, columns: Object.keys(rows[0]), preview: rows.slice(0, 20) };
}

export function savedResearchResult(run: SavedResearch): ResearchResult {
  if (run.status !== "ready") throw new Error(run.error || "该运行仍在后台处理中。");
  return { ok: true, mode: run.mode, style: run.style ?? undefined, archive_id: run.id, origin: run.origin ?? undefined,
    n_rows: run.n_rows ?? undefined, columns: run.columns, preview: run.preview, preview_limited: run.preview_limited,
    files: run.files, export_errors: run.export_errors };
}

async function delay(signal: AbortSignal) {
  signal.throwIfAborted();
  await new Promise<void>(resolve => setTimeout(resolve, 1200));
  signal.throwIfAborted();
}

export async function finalizeResearch(client: HarnessClient, run: SavedResearch, signal: AbortSignal) {
  while (run.status === "pending") {
    await delay(signal);
    run = await client.write<SavedResearch>(researchPath(run.id) + "/finalize", "POST");
    signal.throwIfAborted();
  }
  return run;
}

export async function runHarnessSynthesis(client: HarnessClient, opts: Options, signal: AbortSignal,
  onProgress: (state: ResearchProgress) => void, onReserved: (id: string) => void): Promise<ResearchResult> {
  const common = { mode: opts.mode, style: opts.mode === "training" ? opts.style : null, count: opts.count, formats: opts.formats };
  const runKey = key();
  if (opts.mode === "training" && opts.style === "s3eval") {
    onProgress("sql");
    const pending = await client.write<SavedResearch>(researchBase, "POST", {
      ...common, producer: "sql_exec", difficulty: opts.extra.trim().toLowerCase() || "medium",
    }, runKey);
    onReserved(pending.id);
    return savedResearchResult(await finalizeResearch(client, pending, signal));
  }

  onProgress("submitting");
  const description = opts.mode === "table" ? "生成虚构的科研表格。用户的列与数据要求：" + opts.spec :
    "生成训练样本，输出字段为 " + columns[opts.style as keyof typeof columns] + "。参考 SQL：" + opts.sql;
  const goal = [description, opts.extra, "输出 " + opts.count + " 行。请仅返回由 JSON 对象组成的 JSON 数组，不要写说明。"].join("\n");
  if (goal.length > 8000) throw new Error("合成要求过长，请缩短到 8000 字以内。");
  const source = opts.mode === "training" ? opts.source : undefined;
  const conv = await client.write<Conversation>("/conversations", "POST", { title: "科研数据合成", project_id: source?.project });
  signal.throwIfAborted();
  const pending = await client.write<SavedResearch>(researchBase, "POST", {
    ...common, producer: "dialogue", conversation_id: conv.id, source_id: source?.id, prompt: goal,
  }, runKey);
  onReserved(pending.id);
  onProgress("queued");
  const message = pending.origin?.message_id;
  while (message && !signal.aborted) {
    const page = await client.get<Timeline>(convPath(conv.id) + "/messages", signal);
    const reply: Message | undefined = page.items.find(row => row.id === message);
    if (reply?.status === "running") onProgress("running");
    if (reply?.status === "waiting") throw new Error("合成任务需要处理。请打开「科研数据合成」对话，查看任务详情。");
    if (reply && ["succeeded", "failed", "cancelled", "unavailable"].includes(reply.status ?? "")) break;
    await delay(signal);
  }
  signal.throwIfAborted();
  onProgress("reading");
  return savedResearchResult(await finalizeResearch(client, pending, signal));
}
