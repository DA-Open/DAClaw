import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { createRequire } from "node:module";
import { join } from "node:path";
import { after, before, test } from "node:test";

const { chromium } = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url)("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const evidence = process.env.DARA_FORMAL_ASSESSMENT_EVIDENCE;
const formal = "/research/evaluations/formal";
const runsPath = formal + "/runs";
const time = "2026-12-15T06:00:00Z";
const basic = {
  model: "fixture-only", mode: "sample", denominator: 1, model_calls: 3, elapsed_seconds: 1.2,
  task: "fixture-task", grading: "ungraded", judge: null, official_environment: null, recalc_method: null,
  submission_sha256: null,
};
function run(suite, status, result, problem = null) {
  return { id: suite + "-receipt", suite, status, created_at: time, updated_at: time, cancel_requested: false,
    result: { ...basic, suite, ...result }, problem };
}
const records = [
  run("component", "completed", {
    assessment: { kind: "component", outcome: "passed", label: "查询依据核验", detail: "数据查询和行数一致。<strong>仅供核对</strong>" },
    product_worker: true, grading: "passed", judge: "诊断核验器", official_environment: true, submission_sha256: "a".repeat(64),
  }),
  run("component-failed", "completed", {
    assessment: { kind: "component", outcome: "failed", label: "查询依据有缺失", detail: "缺少对应列的核对记录。" },
    product_worker: true, grading: "failed",
  }),
  run("task", "completed", {
    assessment: { kind: "task", outcome: "passed", label: "单题裁判通过", detail: "目标及交付证据均已核对。" },
    product_worker: true, grading: "passed", judge: "fixture task judge",
    build: { version: "0.2.16", revision: "353693ea3512", modified: true },
  }),
  run("human", "completed", {
    assessment: { kind: "human", outcome: "pending", label: "主动提醒待人工评审", detail: "等待评价提醒的时机和帮助性。" },
    product_worker: false,
  }),
  run("failed", "failed", {
    assessment: { kind: "pending", outcome: "pending", label: "尚未进入评分", detail: "执行未交付可评分的结果。" },
    product_worker: false,
  }, "数据源请求超时。\n证据读取阶段未完成。"),
  run("legacy", "completed", { grading: "passed", judge: "Legacy judge" }),
  run("interrupted", "timed_out", {
    model_calls: null, build: { version: "0.2.15", revision: "a".repeat(40), modified: false },
  }, "工作进程在写入完整回执前退出。"),
  run("inconsistent-score", "completed", {
    assessment: { kind: "task", outcome: "passed", label: "暂存评分通过", detail: "尚未记入最终回执。" },
  }),
];
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(() => browser?.close());

async function preview(t, narrow = false) {
  const context = await browser.newContext({ viewport: narrow ? { width: 390, height: 844 } : { width: 1160, height: 880 },
    serviceWorkers: "block" });
  t.after(() => context.close());
  await context.addInitScript(dark => {
    localStorage.setItem("daclaw-locale", dark ? "en" : "zh");
    localStorage.setItem("daraos-harness-theme:assessment-fixture", dark ? "dark" : "light");
    sessionStorage.setItem("daraos-harness-session", "assessment-fixture-only");
  }, narrow);
  await context.route("**/*", async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== origin) return route.abort("blockedbyclient");
    if (!url.pathname.startsWith("/api/harness/")) return route.continue();
    assert.equal(request.method(), "GET");
    const path = url.pathname.replace("/api/harness", "");
    const data = {
      "/auth/feishu/session": { enabled: false },
      "/me/session": { account_id: "assessment-fixture", login_method: "bearer" },
      "/me": { nickname: "科研测试", use_memory: true },
      "/projects": { items: [] },
      "/conversations": { items: [] },
      "/conversations/dara": { id: "assessment-dara", kind: "dara", title: "Dara", pinned: false },
      "/dialogue/skills": { items: [] },
      "/research/runs": { items: [] },
      [formal + "/catalog"]: { enabled: false, reason: null, mode: "formal", cards: [], benchmarks: [] },
      [runsPath]: { items: records.map(record => ({ ...record, result: null })) },
    };
    const detail = records.find(record => path === runsPath + "/" + record.id);
    const json = detail ?? data[path];
    return route.fulfill(json ? { json } : { status: 404, json: {} });
  });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  await page.goto(origin + formal);
  return page;
}

test("a completed run distinguishes component checks from task scores and renders server notes as plain text", async t => {
  const page = await preview(t);
  const receipt = page.getByRole("region", { name: "正式评测回执" });
  const assessment = receipt.getByRole("region", { name: "评估结果" });
  await receipt.getByText("已完成", { exact: true }).waitFor();
  await assessment.getByRole("heading", { name: "组件检查", exact: true }).waitFor();
  await assessment.getByText("通过", { exact: true }).waitFor();
  await receipt.getByText("单题尚未评分。", { exact: true }).waitFor();
  await receipt.getByText("产品 Worker", { exact: true }).waitFor();
  await assessment.getByText(/<strong>仅供核对<\/strong>/).waitFor();
  assert.equal(await assessment.locator("p strong").count(), 0);
  assert.equal(await receipt.getByText("评分通过", { exact: true }).count(), 0);
  assert.equal(await receipt.getByText("诊断核验器", { exact: true }).count(), 0);
  if (evidence) {
    await receipt.scrollIntoViewIfNeeded();
    await page.screenshot({ path: join(evidence, "组件通过-宽屏.png") });
  }

  const history = page.getByRole("region", { name: "正式评测历史" });
  await history.getByRole("button", { name: /^component-failed/ }).click();
  await assessment.getByText("查询依据有缺失", { exact: true }).waitFor();
  await assessment.getByText("未通过", { exact: true }).waitFor();
  assert.equal(await receipt.getByText("评分未通过", { exact: true }).count(), 0);

  await history.getByRole("button", { name: /^task/ }).click();
  await assessment.getByRole("heading", { name: "单题评分", exact: true }).waitFor();
  await assessment.getByText("通过", { exact: true }).waitFor();
  await receipt.getByText("fixture task judge", { exact: true }).waitFor();
  assert.equal(await assessment.getByText("单题尚未评分。", { exact: true }).count(), 0);

  await history.getByRole("button", { name: /^legacy/ }).click();
  await receipt.getByText("评分通过", { exact: true }).waitFor();
  await receipt.getByText("Legacy judge", { exact: true }).waitFor();
  assert.equal(await assessment.count(), 0);
  assert.equal(await receipt.getByText("执行路径", { exact: true }).count(), 0);
});

test("receipt version follows the selected run, with unknown request counts and unscored outcomes preserved", async t => {
  const page = await preview(t, true);
  const history = page.getByRole("region", { name: "Formal evaluation history" });
  const receipt = page.getByRole("region", { name: "Formal evaluation receipt" });
  const build = receipt.locator("dl > div").filter({ has: page.getByText("Run version", { exact: true }) });
  const requests = receipt.locator("dl > div").filter({ has: page.getByText("Model requests", { exact: true }) });

  await history.getByRole("button", { name: /^task/ }).click();
  await build.getByText("0.2.16 · 353693ea3512", { exact: true }).waitFor();
  await build.getByText("Includes local changes", { exact: true }).waitFor();
  await history.getByRole("button", { name: /^interrupted/ }).click();
  await build.getByText("0.2.15 · " + "a".repeat(40), { exact: true }).waitFor();
  assert.equal(await build.getByText("Includes local changes", { exact: true }).count(), 0);
  await requests.getByText(/^Count not recorded/).waitFor();
  await receipt.getByText("Timed out", { exact: true }).waitFor();
  await receipt.getByText("Not scored", { exact: true }).waitFor();
  assert.equal(await receipt.getByText("Passed", { exact: true }).count(), 0);
  assert.ok(await page.locator(".dara-research-content").evaluate(el => el.scrollWidth <= el.clientWidth));
  if (evidence) await receipt.screenshot({ path: join(evidence, "运行中断-长版本号.png") });

  await history.getByRole("button", { name: /^inconsistent-score/ }).click();
  await receipt.getByText("The task has no score yet.", { exact: true }).waitFor();
  assert.equal(await receipt.getByText("Passed", { exact: true }).count(), 0);
  assert.equal(await receipt.getByText("暂存评分通过", { exact: true }).count(), 0);
  assert.equal(await build.count(), 0);

  await history.getByRole("button", { name: /^legacy/ }).click();
  await receipt.getByText("Legacy judge", { exact: true }).waitFor();
  assert.equal(await build.count(), 0);
});

test("English narrow history shows pending human review separately from delivery failure", async t => {
  const page = await preview(t, true);
  const history = page.getByRole("region", { name: "Formal evaluation history" });
  const receipt = page.getByRole("region", { name: "Formal evaluation receipt" });
  const assessment = receipt.getByRole("region", { name: "Assessment result" });
  await history.getByRole("button", { name: /^human/ }).click();
  await receipt.getByText("Completed", { exact: true }).waitFor();
  await assessment.getByRole("heading", { name: "Human review", exact: true }).waitFor();
  await assessment.getByText("Pending", { exact: true }).waitFor();
  await assessment.getByText("主动提醒待人工评审", { exact: true }).waitFor();
  await receipt.getByText("Product Worker not used", { exact: true }).waitFor();

  await history.getByRole("button", { name: /^failed/ }).click();
  await receipt.getByText("Execution failed", { exact: true }).waitFor();
  await assessment.getByRole("heading", { name: "Assessment pending", exact: true }).waitFor();
  await receipt.getByText(/数据源请求超时.*证据读取阶段未完成/s).waitFor();
  assert.equal(await receipt.getByText("Completed", { exact: true }).count(), 0);
  assert.equal(await assessment.getByText("Passed", { exact: true }).count(), 0);
  assert.ok(await page.locator(".dara-research-content").evaluate(el => el.scrollWidth <= el.clientWidth));
  if (evidence) {
    await receipt.scrollIntoViewIfNeeded();
    await page.screenshot({ path: join(evidence, "执行失败-英文窄屏.png") });
  }
});
