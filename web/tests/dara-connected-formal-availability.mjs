import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { createRequire } from "node:module";
import { join } from "node:path";
import { after, before, test } from "node:test";

const { chromium } = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url)("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const evidence = process.env.DARA_FORMAL_AVAILABILITY_EVIDENCE;
const formal = "/research/evaluations/formal";
const runs = formal + "/runs";
const envReason = "正式评测未启用。";
const accountReason = "此账号未获正式评测授权。";
const materialsReason = "服务端缺少该任务的输入材料。";
const quotaReason = "此部署的正式评测额度已用完。";
const gaiaReason = "需授权的 GAIA 验证集题目。";
const time = "2026-12-15T09:00:00Z";
const suite = (i) => ({
  id: i === 0 ? "appworld" : i === 1 ? "gaia" : "fixture-" + i,
  label: i === 0 ? "AppWorld" : i === 1 ? "GAIA" : "Synthetic suite " + i,
  group: "action", task: "fixture", description: "合成目录", max_model_calls: 3, mode: "sample",
});
const entries = Array.from({ length: 24 }, (_, i) => suite(i));

function catalog(state, remaining) {
  const reason = { env: envReason, account: accountReason, materials: "正式评测依赖尚未就绪。", quota: quotaReason }[state];
  const benchmarks = entries.map((entry, index) => ({
    ...entry,
    inputs: state === "materials" || index === 1 && ["ready", "quota"].includes(state) ? "missing" : state === "ready" ? "present" : "unknown",
    available: state === "ready" && index !== 1,
    reason: state === "materials" ? materialsReason : index === 1 && ["ready", "quota"].includes(state) ? gaiaReason : reason ?? null,
  }));
  return {
    mode: "formal", enabled: state === "ready", reason: reason ?? null, benchmarks, cards: benchmarks.slice(0, 2),
    model: "fixture-model", ...(remaining === undefined ? {} : { run_limit: 3, runs_remaining: remaining }),
  };
}

let browser;
before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(() => browser?.close());

async function pageFor(t, resolve, { narrow = false, locale = "zh" } = {}) {
  const context = await browser.newContext({ viewport: narrow ? { width: 390, height: 844 } : { width: 1160, height: 900 },
    serviceWorkers: "block" });
  t.after(() => context.close());
  await context.addInitScript(language => {
    localStorage.setItem("daclaw-locale", language);
    sessionStorage.setItem("daraos-harness-session", "formal-availability-fixture");
  }, locale);
  await context.route("**/*", async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== origin) return route.abort("blockedbyclient");
    if (!url.pathname.startsWith("/api/harness/")) return route.continue();
    const path = url.pathname.replace("/api/harness", "");
    const views = {
      "/auth/feishu/session": { enabled: false },
      "/me/session": { account_id: "formal-availability-fixture", login_method: "bearer" },
      "/me": { nickname: "评测预览", use_memory: true },
      "/projects": { items: [] }, "/conversations": { items: [] },
      "/conversations/dara": { id: "qa-dara", title: "Dara", kind: "dara", pinned: false },
      "/dialogue/skills": { items: [] },
    };
    const override = await resolve(path, request);
    return route.fulfill(override ?? (views[path] ? { json: views[path] } : { status: 404, json: {} }));
  });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  await page.goto(origin + formal);
  return page;
}

test("global preflight explains each blocker once, refreshes in place and rechecks quota after a confirmed run", async t => {
  let state = "env";
  let record;
  let writes = 0;
  const page = await pageFor(t, (path, req) => {
    if (path === formal + "/catalog") return { json: catalog(state, state === "ready" ? 1 : state === "quota" ? 0 : undefined) };
    if (path === runs && req.method() === "GET") return { json: { items: record ? [{ ...record, result: null }] : [] } };
    if (path === runs && req.method() === "POST") {
      assert.deepEqual(req.postDataJSON(), { suite: "appworld", confirm_paid: true });
      assert.ok(req.headers()["idempotency-key"]);
      writes++;
      state = "quota";
      record = {
        id: "last-allowance", suite: "appworld", status: "completed", cancel_requested: false,
        created_at: time, updated_at: time, problem: null,
        result: { suite: "appworld", task: "fixture", grading: "ungraded", mode: "sample",
          assessment: { kind: "component", outcome: "passed", label: "组件结果", detail: "只核对指定的组件。" } },
      };
      return { status: 202, json: record };
    }
    if (path === runs + "/last-allowance") return { json: record };
  });
  const tasks = page.getByRole("region", { name: "评测任务" });
  const refresh = tasks.getByRole("button", { name: "刷新可用状态" });
  const start = tasks.getByRole("button", { name: "提交正式评测" });
  const first = tasks.getByRole("radio", { name: /AppWorld/ });
  await tasks.getByText("需要配置评测服务", { exact: true }).waitFor();
  await tasks.getByText("显示 24 / 24 项").waitFor();
  assert.equal(await tasks.getByText(envReason, { exact: true }).count(), 1);
  assert.equal(await first.isDisabled(), true);
  if (evidence) await page.screenshot({ path: join(evidence, "环境禁用-宽屏.png") });
  state = "account";
  await refresh.click();
  await tasks.getByText("当前账号缺少权限", { exact: true }).waitFor();
  assert.equal(await tasks.getByText(accountReason, { exact: true }).count(), 1);
  state = "materials";
  await refresh.click();
  await tasks.getByText("题库材料尚未就绪", { exact: true }).waitFor();
  assert.equal(await tasks.getByText(materialsReason, { exact: true }).count(), 1);
  assert.equal(await start.isDisabled(), true);

  state = "ready";
  await refresh.click();
  await tasks.getByText("本部署累计剩余 1 / 3 次", { exact: true }).waitFor();
  await tasks.getByText(gaiaReason, { exact: true }).waitFor();
  await first.check();
  await start.click();
  const dialog = page.getByRole("dialog", { name: "确认付费运行" });
  await dialog.getByText(/最多发起 3 次 fixture-model/).waitFor();
  assert.equal(writes, 0);
  await dialog.getByRole("button", { name: "确认付费运行" }).click();
  await tasks.getByText("本部署累计剩余 0 / 3 次", { exact: true }).waitFor();
  assert.equal(await tasks.getByText(quotaReason, { exact: true }).count(), 1);
  assert.equal(await tasks.getByText("可运行", { exact: true }).count(), 0);
  assert.equal(await start.isDisabled(), true);
  assert.equal(await first.isDisabled(), true);
  assert.equal(writes, 1);
  const receipt = page.getByRole("region", { name: "正式评测回执" });
  await receipt.getByText("单题尚未评分。").waitFor();
  await tasks.getByRole("link", { name: "查看当前回执" }).click();
});

test("narrow English review keeps execution locked during refresh and explains an HTTP permission error", async t => {
  let state = "denied";
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const page = await pageFor(t, async (path, req) => {
    assert.equal(req.method(), "GET");
    if (path === runs) return { json: { items: [] } };
    if (path !== formal + "/catalog") return undefined;
    if (state === "denied") return { status: 403, json: { message: "permission denied" } };
    if (state === "checking") {
      await pending;
      return { json: catalog("quota", 0) };
    }
    return { json: catalog("ready", 2) };
  }, { narrow: true, locale: "en" });
  const tasks = page.getByRole("region", { name: "Benchmark tasks" });
  const refresh = tasks.getByRole("button", { name: "Refresh availability" });
  await tasks.getByRole("alert").getByText("Account access required", { exact: true }).waitFor();
  state = "ready";
  await refresh.click();
  const first = tasks.getByRole("radio", { name: /AppWorld/ });
  await first.check();
  state = "checking";
  await refresh.click();
  await tasks.getByText("Loading benchmark tasks…", { exact: true }).waitFor();
  assert.equal(await first.isDisabled(), true);
  release();
  await tasks.getByText("0 of 3 submissions left for this deployment", { exact: true }).waitFor();
  assert.equal(await tasks.getByRole("button", { name: "Submit formal evaluation" }).isDisabled(), true);
  assert.equal(await tasks.getByText("Can run", { exact: true }).count(), 0);
  assert.equal(await first.isChecked(), false);
  assert.ok(await page.locator(".dara-research-content").evaluate(node => node.clientWidth === node.scrollWidth));
  if (evidence) await page.screenshot({ path: join(evidence, "额度用尽-英文窄屏.png") });
});
