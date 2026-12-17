import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { createRequire } from "node:module";
import { join } from "node:path";
import { after, before } from "node:test";

const { chromium } = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url)("playwright-core");
export const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const evidence = process.env.DARA_WORKBENCH_EVIDENCE;
export const base = "/research/evaluations";
export const resource = base + "/workbench";
export const time = "2026-12-16T08:00:00Z";
export const row = (overrides = {}) => ({
  id: "record", suite: "tables", label: "表格研究基准", split: "test", kind: "task",
  status: "completed", created_at: time, updated_at: time, total: 11, planned: 2, finished: 2,
  submitted: 2, graded: 2, passed: 0, errors: 0, calls: null, max_calls: 6, model: null, source: "formal",
  ...overrides,
});
let browser;
before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(() => browser?.close());

export async function preview(t, { handle, desktop = false, english = false, dark = false, width = 1160, height = 860 }) {
  const context = await browser.newContext({ viewport: { width, height }, serviceWorkers: "block" });
  t.after(() => context.close());
  await context.addInitScript(({ desktop, english, dark }) => {
    localStorage.setItem("daclaw-locale", english ? "en" : "zh");
    localStorage.setItem("daraos-harness-theme:eval-owner", dark ? "dark" : "light");
    if (!sessionStorage.getItem("daraos-harness-session")) sessionStorage.setItem("daraos-harness-session", "fixture-eval-only");
    if (desktop) {
      window.picks = [];
      window.daraDesktop = { credentialIsolation: false, managedLocal: true,
        capabilities: async () => ({ remember: false, notifications: false }),
        pickEvaluationFolder: async kind => {
          const next = window.picks.shift();
          if (!next || next.kind !== kind) throw new Error("Unexpected folder picker");
          return next.value;
        } };
    }
  }, { desktop, english, dark });
  const calls = [];
  await context.route("**/*", async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== origin) return route.abort("blockedbyclient");
    if (!url.pathname.startsWith("/api/harness/")) return route.continue();
    const path = url.pathname.replace("/api/harness", "");
    const method = request.method();
    const body = method === "POST" ? request.postDataJSON() : null;
    const entry = { path, method, body, key: request.headers()["idempotency-key"], auth: request.headers().authorization };
    calls.push(entry);
    const data = {
      "/auth/feishu/session": { enabled: false },
      "/me/session": { account_id: "eval-owner", login_method: "bearer" },
      "/me": { nickname: "科研验收", use_memory: true },
      "/projects": { items: [] },
      "/conversations": { items: [] },
      "/conversations/dara": { id: "fixture-dara", kind: "dara", title: "Dara", pinned: false },
      "/dialogue/skills": { items: [] },
    };
    const response = await handle(entry, route);
    if (response === false) return;
    return route.fulfill(response ?? (data[path] ? { json: data[path] } : { status: 404, json: {} }));
  });
  const page = await context.newPage();
  page.setDefaultTimeout(4000);
  return { page, calls };
}

export async function screenshot(page, name) {
  if (!evidence) return;
  const viewport = page.viewportSize();
  if (viewport) await page.mouse.move(viewport.width - 2, viewport.height - 2);
  await page.screenshot({ path: join(evidence, name + ".png"), animations: "disabled" });
}

export const benchmarks = [
  { suite: "tables", label: "表格研究基准", kind: "task", group: "data", calls_per_case: 3 },
  { suite: "memory", label: "记忆研究基准", kind: "component", group: "memory", calls_per_case: 4,
    download: { bytes: 1048576, host: "benchmarks.example.invalid" } },
];
export const board = (rest = {}) => ({ mode: "desktop", results: [], benchmarks, model_source: "account", ...rest });
export const inspect = (suite, ref) => ({
  suite, dataset_ref: ref, split: "test", available: 2, total: 11, label: "合成题库目录",
  kind: suite === "memory" ? "component" : "task", calls_per_case: 3,
});
export const plan = (body, id = "plan-1") => ({
  plan_id: id, suite: body.suite, split: "test", kind: body.suite === "memory" ? "component" : "task",
  planned: body.count, offset: body.offset, recipient: "api.openai.com", total: 11, max_calls: body.count * 3,
  model: "gpt-6.2-sol", effort: "low", output_label: "默认结果目录", model_source: "account",
});
export const queuePick = (page, kind, value) => page.evaluate(({ kind, value }) => window.picks.push({ kind, value }), { kind, value });
export const openSetup = async page => {
  await page.getByRole("button", { name: "新建评测" }).press("Enter");
  return page.getByRole("dialog", { name: "新建评测" });
};
export const pickData = async (page, setup, ref = "data-ticket") => {
  await queuePick(page, "dataset", { ref, label: "合成题库目录" });
  await setup.getByRole("button", { name: "选择数据" }).click();
};
