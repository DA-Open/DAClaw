import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const evidence = process.env.DARA_FORMAL_EVIDENCE;
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const base = "/research/evaluations";
const list = base + "/runs";
const started = "2026-12-14T10:00:00Z";
const cards = [
  { id: "data", label: "数据分析合成验证", description: "验证数据分析流程。", available: true, reason: null },
  { id: "memory", label: "历史引用合成验证", description: "验证历史引用。", available: true, reason: null },
  { id: "sheet", label: "Excel 改写与重算", description: "验证工作簿重算。", available: false, reason: "当前服务器没有重算环境。" },
  { id: "events", label: "跨应用动态任务", description: "验证模拟应用事件。", available: true, reason: null },
  { id: "replan", label: "跨应用重规划", description: "验证模拟日历、待办和站内提醒的重排、冲突恢复与去重。", available: true, reason: null },
];
const catalog = { enabled: true, reason: null, mode: "offline_validation", formal_model: "gpt-6.2-sol", cards };
const newRun = (id, cases) => ({
  id, cases, status: "queued", cancel_requested: false, created_at: started, updated_at: started, problem: null, result: null,
});
const summary = run => ({ ...run, result: null });
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(async () => browser?.close());

async function makePage(t, account, handle, viewport = { width: 1060, height: 870 }, { locale = "zh", dark = false } = {}) {
  const context = await browser.newContext({ viewport });
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  await page.addInitScript(({ actor, locale, dark }) => {
    localStorage.setItem("daclaw-locale", locale);
    if (dark) localStorage.setItem("daraos-harness-theme:" + actor, "dark");
    sessionStorage.setItem("daraos-harness-session", actor);
  }, { actor: account, locale, dark });
  await page.route("**/api/harness/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace("/api/harness", "");
    if (path === "/auth/feishu/session") return route.fulfill({ json: { enabled: true } });
    assert.equal(request.headers().authorization, "Bearer " + account);
    const known = {
      "/me/session": { account_id: account, login_method: "bearer" },
      "/me": { nickname: "科研测试", use_memory: true },
      "/conversations": { items: [] },
      "/conversations/dara": { id: "dara", title: "Dara", kind: "dara", pinned: false },
      "/projects": { items: [] },
      "/dialogue/skills": { items: [] },
      "/research/runs": { items: [] },
    };
    const response = known[path] ? { json: known[path] } : handle({ path, request });
    return route.fulfill(response ?? { status: 404, json: { message: "未找到" } });
  });
  return page;
}

test("evaluation cards submit only ids, retry idempotently, and restore the completed receipt from account history", async t => {
  let run;
  let idempotency;
  let submitCount = 0;
  let detailReads = 0;
  let formalRequests = 0;
  const handle = ({ path, request }) => {
    if (path.startsWith(base + "/formal")) formalRequests++;
    if (path === base + "/catalog") return { json: catalog };
    if (path === list && request.method() === "GET") return { json: { items: run ? [summary(run)] : [] } };
    if (path === list && request.method() === "POST") {
      submitCount++;
      assert.deepEqual(request.postDataJSON(), { cases: ["data", "memory"] });
      const requestKey = request.headers()["idempotency-key"];
      assert.ok(requestKey);
      assert.notEqual(requestKey, request.headers().authorization);
      if (submitCount === 1) {
        idempotency = requestKey;
        run = newRun("eval_offline_fixture", ["data", "memory"]);
        return { status: 503, json: { message: "请求回执暂不可用" } };
      }
      assert.equal(requestKey, idempotency);
      return { status: 202, json: run };
    }
    if (path === list + "/eval_offline_fixture") {
      detailReads++;
      return { json: run };
    }
  };

  const page = await makePage(t, "evaluation-owner", handle);
  await page.goto(origin + "/research/synthesis");
  await page.getByRole("navigation", { name: "科研子页面" }).getByRole("link", { name: "评测执行" }).click();
  await page.getByRole("heading", { name: "评测执行" }).waitFor();
  await page.getByText("离线验证不会产生模型费用，结果不计入排行榜。", { exact: true }).waitFor();
  assert.equal(await page.getByRole("navigation", { name: "评测模式" }).getByRole("link", { name: "离线验证" }).getAttribute("aria-current"), "page");
  await page.getByRole("checkbox", { name: /跨应用重规划/ }).waitFor();
  const first = page.getByRole("checkbox", { name: /数据分析合成验证/ });
  const second = page.getByRole("checkbox", { name: /历史引用合成验证/ });
  const third = page.getByRole("checkbox", { name: /跨应用动态任务/ });
  const sheet = page.getByRole("checkbox", { name: /Excel 改写与重算/ });
  const start = page.getByRole("button", { name: "开始离线验证" });
  assert.equal(await start.isDisabled(), true);
  assert.equal(await sheet.isDisabled(), true);
  await first.check();
  await second.check();
  assert.equal(await third.isDisabled(), true);
  assert.equal(await first.isDisabled(), false);
  await start.click();
  await page.getByRole("alert").filter({ hasText: "请求回执暂不可用" }).waitFor();
  await first.uncheck();
  await first.check();
  await start.click();
  const receipt = page.getByRole("region", { name: "运行回执" });
  await receipt.getByText("已排队", { exact: true }).waitFor();
  run = { ...run, status: "running", updated_at: "2026-12-14T10:00:01Z" };
  await receipt.getByText("执行中", { exact: true }).waitFor();
  run = { ...run, status: "completed", updated_at: "2026-12-14T10:00:02Z",
    result: { denominator: 2, model: "scripted", official_judge: false, cases: [
      { id: "data", status: "delivered", verified: true, elapsed_ms: 125, model_calls: 1,
        tool_actions: 2, sha256: "c".repeat(64), trace: ["数据校验轨迹"], detail: "数据分析回执。" },
      { id: "memory", status: "unsupported", verified: false, elapsed_ms: 8, model_calls: 0,
        tool_actions: 0, sha256: null, trace: [], detail: "当前样例不支持。" },
    ] } };
  await receipt.getByText("本次验证 2 张任务卡", { exact: false }).waitFor();
  const digest = receipt.getByText("SHA-256 " + "c".repeat(64), { exact: true });
  assert.equal(await digest.isVisible(), false);
  await receipt.getByText("执行摘要").click();
  await receipt.getByText("数据校验轨迹").waitFor();
  await digest.waitFor({ state: "visible" });
  await Promise.all([
    page.waitForResponse(response => response.url().endsWith(list)),
    page.getByRole("button", { name: "刷新运行历史" }).click(),
  ]);
  await receipt.getByText("数据分析回执。", { exact: true }).waitFor();

  await page.getByRole("navigation", { name: "科研子页面" }).getByRole("link", { name: "数据合成" }).click();
  const beforeReopen = detailReads;
  await page.getByRole("navigation", { name: "科研子页面" }).getByRole("link", { name: "评测执行" }).click();
  await receipt.getByText("数据分析回执。", { exact: true }).waitFor();
  assert.ok(detailReads > beforeReopen);
  const history = page.getByRole("region", { name: "运行历史" });
  await Promise.all([
    page.waitForResponse(response => response.url().endsWith(list + "/eval_offline_fixture")),
    history.getByRole("button", { name: /数据分析合成验证/ }).click(),
  ]);
  await receipt.getByText("数据分析回执。", { exact: true }).waitFor();
  assert.equal(submitCount, 2);
  assert.equal(formalRequests, 0);

  const peer = await makePage(t, "evaluation-peer", ({ path }) => {
    if (path === base + "/catalog") return { json: catalog };
    if (path === list) return { json: { items: [] } };
  }, { width: 390, height: 844 });
  await peer.goto(origin + "/research/synthesis");
  await peer.getByRole("button", { name: "打开侧栏" }).click();
  await peer.getByRole("navigation", { name: "科研子页面" }).getByRole("link", { name: "评测执行" }).click();
  await peer.getByText("暂无账号运行记录。").waitFor();
  assert.equal(await peer.locator(".dara-drawer-open").count(), 0);
  assert.equal(await peer.getByRole("region", { name: "运行回执" }).count(), 0);
  assert.equal(await peer.locator(".dara-research-content").evaluate(element => element.scrollWidth > element.clientWidth), false);
});

test("a conflict replaces the idempotency key for the next submission", async t => {
  const keys = [];
  const run = newRun("eval_conflict_recovered", ["data"]);
  const page = await makePage(t, "evaluation-collision", ({ path, request }) => {
    if (path === base + "/catalog") return { json: catalog };
    if (path === list && request.method() === "POST") {
      keys.push(request.headers()["idempotency-key"]);
      return keys.length === 1
        ? { status: 409, json: { message: "此提交标识已用于另一组评测卡。" } }
        : { status: 202, json: run };
    }
    if (path === list) return { json: { items: keys.length === 2 ? [run] : [] } };
    if (path === list + "/" + run.id) return { json: run };
  });
  await page.goto(origin + base);
  await page.getByRole("checkbox", { name: /数据分析合成验证/ }).check();
  const start = page.getByRole("button", { name: "开始离线验证" });
  await start.click();
  await page.getByRole("alert").getByText("此提交标识已用于另一组评测卡。").waitFor();
  await start.click();
  await page.getByRole("region", { name: "运行回执" }).getByText("已排队", { exact: true }).waitFor();
  assert.equal(keys.length, 2);
  assert.ok(keys.every(Boolean));
  assert.notEqual(keys[0], keys[1]);
});

test("a disabled catalog keeps history readable and cancellation awaits a terminal scheduler receipt", async t => {
  let run = { ...newRun("eval_cancellation_fixture", ["events"]), status: "running" };
  let cancels = 0;
  const page = await makePage(t, "evaluation-canceller", ({ path, request }) => {
    if (path === base + "/catalog") return { json: { ...catalog, enabled: false, reason: "此环境暂未配置评测执行。" } };
    if (path === list) return { json: { items: [summary(run)] } };
    if (path === list + "/eval_cancellation_fixture") return { json: run };
    if (path === list + "/eval_cancellation_fixture/cancel" && request.method() === "POST") {
      cancels++;
      run = { ...run, cancel_requested: true, updated_at: "2026-12-14T10:00:01Z" };
      return { json: run };
    }
  });
  await page.goto(origin + base);
  await page.getByText("此环境暂未配置评测执行。").waitFor();
  assert.equal(await page.getByRole("button", { name: "开始离线验证" }).isDisabled(), true);
  const receipt = page.getByRole("region", { name: "运行回执" });
  await receipt.getByRole("button", { name: "取消运行" }).click();
  await receipt.getByText("取消中", { exact: true }).waitFor();
  assert.equal(await receipt.getByRole("button", { name: "取消运行" }).count(), 0);
  run = { ...run, status: "cancelled", updated_at: "2026-12-14T10:00:02Z" };
  await receipt.getByText("已取消", { exact: true }).waitFor();
  assert.equal(cancels, 1);
});

test("catalog connection errors never enable submission", async t => {
  const run = { ...newRun("eval_timeout_fixture", ["memory"]), status: "timed_out", problem: "评测超过执行时限。" };
  const page = await makePage(t, "evaluation-unavailable", ({ path }) => {
    if (path === base + "/catalog") return { status: 503, json: { message: "服务不可用" } };
    if (path === list) return { json: { items: [summary(run)] } };
    if (path === list + "/eval_timeout_fixture") return { json: run };
  });
  await page.goto(origin + base);
  await page.getByRole("alert").filter({ hasText: "评测执行服务暂不可用。" }).waitFor();
  assert.equal(await page.getByRole("button", { name: "开始离线验证" }).isDisabled(), true);
  const receipt = page.getByRole("region", { name: "运行回执" });
  await receipt.getByText("已超时", { exact: true }).waitFor();
  await receipt.getByText("评测超过执行时限。", { exact: true }).waitFor();
});

const formal = base + "/formal";
const formalRuns = formal + "/runs";
const formalCatalog = {
  enabled: true, reason: null, mode: "formal", model: "gpt-6.2-sol", reasoning_effort: "low", max_model_calls: 2,
  cards: [
    { id: "appworld", label: "AppWorld", description: "使用 AppWorld 评分器。", task: "82e2fac_1", available: true, reason: null },
    { id: "sheet", label: "SpreadsheetBench", description: "使用工作簿评分器。", task: "Template/11_02",
      available: false, reason: "当前服务器未配置表格重算程序。" },
  ],
};
const newFormalRun = (id, suite = "appworld") => ({ ...newRun(id, undefined), suite });
const formalReceipt = (grading) => ({
  suite: "appworld", task: "82e2fac_1", model: "gpt-6.2-sol", denominator: 1, model_calls: 2,
  elapsed_seconds: 3.2, submission_sha256: "f".repeat(64), grading, judge: "AppWorld official check",
  official_environment: true, recalc_method: null,
});

async function chooseFormalRun(page) {
  await page.getByRole("radio", { name: /AppWorld/ }).check();
  await page.getByRole("button", { name: "提交正式评测" }).click();
  const dialog = page.getByRole("dialog", { name: "确认付费运行" });
  await dialog.getByText(/已发出的请求仍可能计费/).waitFor();
  return dialog;
}

test("formal execution requires confirmation and reuses an uncertain submission across a reload", async t => {
  let run;
  const posted = [];
  const page = await makePage(t, "formal-evaluation-owner", ({ path, request }) => {
    if (path === base + "/catalog") return { json: catalog };
    if (path === formal + "/catalog") return { json: formalCatalog };
    if (path === list) return { json: { items: [] } };
    if (path === formalRuns && request.method() === "GET") return { json: { items: run ? [summary(run)] : [] } };
    if (path === formalRuns && request.method() === "POST") {
      const keys = request.headers();
      posted.push(keys["idempotency-key"]);
      assert.deepEqual(request.postDataJSON(), { suite: "appworld", confirm_paid: true });
      assert.ok(keys["idempotency-key"]);
      if (posted.length === 1) {
        run = newFormalRun("eval_formal_uncertain");
        return { status: 503, json: { message: "提交状态未知" } };
      }
      return { status: 202, json: run };
    }
    if (path === formalRuns + "/eval_formal_uncertain") return { json: run };
  });
  await page.goto(origin + base);
  await page.getByRole("button", { name: "开始离线验证" }).waitFor();
  assert.equal(posted.length, 0);
  await page.getByRole("navigation", { name: "评测模式" }).getByRole("link", { name: "正式评测" }).click();
  await page.waitForURL(origin + formal);
  assert.equal(await page.getByRole("radio", { name: /SpreadsheetBench/ }).isDisabled(), true);
  await page.getByText("当前服务器未配置表格重算程序。").waitFor();
  const dialog = await chooseFormalRun(page);
  await dialog.getByText(/gpt-6\.2-sol · low/).waitFor();
  await dialog.getByRole("button", { name: "返回" }).click();
  assert.equal(posted.length, 0);
  await page.getByRole("button", { name: "提交正式评测" }).click();
  await dialog.getByRole("button", { name: "确认付费运行" }).click();
  await page.getByRole("alert").filter({ hasText: "提交状态未知" }).waitFor();
  await page.reload();
  await page.getByRole("link", { name: "科研", exact: true }).click();
  await page.getByRole("navigation", { name: "科研子页面" }).getByRole("link", { name: "评测执行" }).click();
  await page.getByRole("navigation", { name: "评测模式" }).getByRole("link", { name: "正式评测" }).click();
  const retryDialog = await chooseFormalRun(page);
  await Promise.all([
    page.waitForResponse(response => response.url().endsWith(formalRuns) && response.request().method() === "POST" && response.status() === 202),
    retryDialog.getByRole("button", { name: "确认付费运行" }).click(),
  ]);
  const receipt = page.getByRole("region", { name: "正式评测回执" });
  await receipt.getByText("已排队", { exact: true }).waitFor();
  assert.equal(posted.length, 2);
  assert.equal(posted[1], posted[0]);
  run = { ...run, status: "completed", updated_at: "2026-12-14T10:00:02Z", result: formalReceipt("failed") };
  await receipt.getByText("评分未通过", { exact: true }).waitFor();
  await receipt.getByText("AppWorld official check", { exact: true }).waitFor();
  assert.equal(await receipt.getByText("未评分", { exact: true }).count(), 0);
  await receipt.getByText("提交文件摘要").click();
  await receipt.getByText("SHA-256 " + "f".repeat(64), { exact: true }).waitFor();
});

test("a formal conflict allows a new confirmed key; cancellation is shown as ungraded", async t => {
  let run;
  const keys = [];
  const page = await makePage(t, "formal-evaluation-canceller", ({ path, request }) => {
    if (path === formal + "/catalog") return { json: formalCatalog };
    if (path === formalRuns && request.method() === "GET") return { json: { items: run ? [summary(run)] : [] } };
    if (path === formalRuns && request.method() === "POST") {
      keys.push(request.headers()["idempotency-key"]);
      if (keys.length === 1) return { status: 409, json: { message: "本次未受理" } };
      run = { ...newFormalRun("eval_formal_cancelled"), status: "running" };
      return { status: 202, json: run };
    }
    if (path === formalRuns + "/eval_formal_cancelled") return { json: run };
    if (path === formalRuns + "/eval_formal_cancelled/cancel" && request.method() === "POST") {
      run = { ...run, cancel_requested: true, updated_at: "2026-12-14T10:00:03Z" };
      return { json: run };
    }
  });
  await page.goto(origin + formal);
  await (await chooseFormalRun(page)).getByRole("button", { name: "确认付费运行" }).click();
  await page.getByRole("alert").filter({ hasText: "本次未受理" }).waitFor();
  await (await chooseFormalRun(page)).getByRole("button", { name: "确认付费运行" }).click();
  const receipt = page.getByRole("region", { name: "正式评测回执" });
  await receipt.getByText("执行中", { exact: true }).waitFor();
  assert.equal(keys.length, 2);
  assert.notEqual(keys[0], keys[1]);
  await receipt.getByRole("button", { name: "取消运行" }).click();
  await receipt.getByText("取消中", { exact: true }).waitFor();
  run = { ...run, status: "cancelled", cancel_requested: false, updated_at: "2026-12-14T10:00:04Z" };
  await receipt.getByText("未评分", { exact: true }).waitFor();
  await receipt.getByText("已取消", { exact: true }).waitFor();
  assert.equal(await receipt.getByText("评分未通过", { exact: true }).count(), 0);
});

test("formal authorization loss disables submissions and preserves an existing success receipt", async t => {
  const run = { ...newFormalRun("eval_formal_history"), status: "completed", result: formalReceipt("passed") };
  let posts = 0;
  const page = await makePage(t, "formal-evaluation-revoked", ({ path, request }) => {
    if (path === formal + "/catalog") return { json: { ...formalCatalog, enabled: false, reason: "当前账号未获正式评测授权。" } };
    if (path === formalRuns && request.method() === "GET") return { json: { items: [summary(run)] } };
    if (path === formalRuns && request.method() === "POST") posts++;
    if (path === formalRuns + "/eval_formal_history") return { json: run };
  }, { width: 390, height: 844 });
  await page.goto(origin + formal);
  await page.getByText("当前账号未获正式评测授权。", { exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "提交正式评测" }).isDisabled(), true);
  assert.equal(await page.getByRole("radio", { name: /AppWorld/ }).isDisabled(), true);
  await page.getByRole("region", { name: "正式评测回执" }).getByText("评分通过", { exact: true }).waitFor();
  assert.equal(posts, 0);
  assert.equal(await page.locator(".dara-research-content").evaluate(element => element.scrollWidth > element.clientWidth), false);
});

const sample = {
  id: "new-memory-suite", label: "Memory sample", task: "memory-fixture-1", description: "Synthetic sample only.",
  group: "memory", available: true, reason: null, max_model_calls: 7, mode: "sample", inputs: "partial", assessment_kind: "component",
};
const inspectOnly = {
  id: "new-inspection-suite", label: "Proactive inspection", task: "inspection-fixture-1", description: "Synthetic input check.",
  group: "proactive", available: false, reason: "公开材料尚未齐全。", max_model_calls: 0, mode: "inspect", inputs: "missing",
};
const extendedCatalog = {
  ...formalCatalog,
  benchmarks: [
    { ...formalCatalog.cards[0], group: "action", max_model_calls: 2, mode: "graded", inputs: "present" },
    { ...formalCatalog.cards[1], group: "data", max_model_calls: 3, mode: "graded", inputs: "present" },
    sample, inspectOnly,
    ...Array.from({ length: 20 }, (_, i) => ({
      ...inspectOnly, id: "fixture-suite-" + i, label: "Fixture benchmark " + (i + 1),
      group: i < 10 ? "data" : i < 16 ? "action" : "proactive", inputs: "unknown",
    })),
    { ...sample, label: "Duplicate sample label" },
  ],
};

test("formal catalog deduplicates 24 suites, filters groups and confirms the selected sample's request limit", async t => {
  let run;
  const requests = [];
  const old = {
    ...newFormalRun("eval_old_inspection", "unlisted-inspection"), status: "completed",
    result: { ...formalReceipt("ungraded"), suite: "unlisted-inspection", mode: "inspect", task: "older-task" },
  };
  const page = await makePage(t, "formal-new-catalog", ({ path, request }) => {
    if (path === formal + "/catalog") return { json: extendedCatalog };
    if (path === formalRuns && request.method() === "GET") return { json: { items: run ? [summary(run), summary(old)] : [summary(old)] } };
    if (path === formalRuns + "/" + old.id) return { json: old };
    if (path === formalRuns && request.method() === "POST") {
      requests.push({ body: request.postDataJSON(), key: request.headers()["idempotency-key"] });
      run = newFormalRun("eval_new_sample", sample.id);
      return { status: 202, json: run };
    }
    if (path === formalRuns + "/eval_new_sample") return { json: run };
  });
  await page.goto(origin + formal);
  const tasks = page.getByRole("region", { name: "评测任务" });
  await tasks.getByText("显示 24 / 24 项").waitFor();
  assert.equal(await tasks.getByRole("radio").count(), 24);
  assert.equal(await tasks.getByRole("radio", { name: /Duplicate sample label/ }).count(), 0);
  const group = tasks.getByRole("combobox", { name: "基准分组" });
  await group.selectOption("proactive");
  const unavailable = tasks.getByRole("radio", { name: /Proactive inspection/ });
  assert.equal(await unavailable.isDisabled(), true);
  await tasks.getByText("公开材料尚未齐全。").first().waitFor();
  await group.selectOption("memory");
  await tasks.getByText("显示 1 / 24 项").waitFor();
  assert.equal(await tasks.getByRole("radio", { name: /AppWorld/ }).count(), 0);
  await tasks.getByText("材料部分就绪", { exact: true }).waitFor();
  await tasks.getByText("预期局部核验", { exact: true }).waitFor();
  await tasks.getByRole("radio", { name: /Memory sample/ }).check();
  await tasks.getByRole("button", { name: "提交正式评测" }).click();
  const confirmation = page.getByRole("dialog", { name: "确认付费运行" });
  await confirmation.getByText(/最多发起 7 次 gpt-6.2-sol/).waitFor();
  await confirmation.getByText("预期局部核验", { exact: true }).waitFor();
  assert.deepEqual(requests, []);
  await confirmation.getByRole("button", { name: "确认付费运行" }).click();
  const receipt = page.getByRole("region", { name: "正式评测回执" });
  await receipt.getByText("已排队", { exact: true }).waitFor();
  assert.equal(requests.length, 1);
  assert.deepEqual(requests[0].body, { suite: sample.id, confirm_paid: true });
  assert.ok(requests[0].key);
  run = { ...run, status: "completed", updated_at: "2026-12-14T10:00:05Z",
    result: { ...formalReceipt("ungraded"), suite: sample.id, mode: "sample", task: sample.task, model_calls: 5 } };
  await receipt.getByText("样本已生成，尚未评分。").waitFor();
  assert.equal(await receipt.getByText("已评分", { exact: true }).count(), 0);
  assert.equal(await receipt.getByText("AppWorld official check", { exact: true }).count(), 0);
  await receipt.getByText("单题样本", { exact: true }).waitFor();
  if (evidence) await page.screenshot({ path: join(evidence, "formal-sample-zh.png") });

  const history = page.getByRole("region", { name: "正式评测历史" });
  await history.getByRole("button", { name: /unlisted-inspection/ }).click();
  await receipt.getByText("材料检查已完成，尚未评分。").waitFor();
  await history.getByRole("button", { name: /Memory sample/ }).click();
  await receipt.getByText("样本已生成，尚未评分。").waitFor();
});

test("catalog search and sticky submission keep assessment scope and quota visible on narrow screens", async t => {
  const benchmarks = extendedCatalog.benchmarks.map(card => card.id === "new-inspection-suite"
    ? { ...card, assessment_kind: "human" } : card);
  const page = await makePage(t, "formal-layout", ({ path, request }) => {
    if (path === formal + "/catalog") return { json: { ...extendedCatalog, benchmarks, runs_remaining: 2, run_limit: 3 } };
    if (path === formalRuns && request.method() === "GET") return { json: { items: [] } };
    assert.notEqual(request.method(), "POST");
  }, { width: 1366, height: 920 });
  await page.goto(origin + formal);
  const tasks = page.getByRole("region", { name: "评测任务" });
  const search = tasks.getByRole("searchbox", { name: "搜索基准" });
  const group = tasks.getByRole("combobox", { name: "基准分组" });
  await tasks.getByText("显示 24 / 24 项").waitFor();
  await tasks.getByText("需人工评审", { exact: true }).waitFor();
  const history = page.getByRole("region", { name: "正式评测历史" });
  await history.getByRole("button", { name: "查找评测任务" }).click();
  await search.fill("MEMORY fixture-1");
  await tasks.getByText("显示 1 / 24 项").waitFor();
  assert.equal(await tasks.getByRole("radio").count(), 1);
  await group.selectOption("data");
  await tasks.getByText("没有找到匹配的基准。").waitFor();
  await tasks.getByRole("button", { name: "清除搜索" }).click();
  assert.equal(await search.evaluate(input => input === document.activeElement), true);
  await tasks.getByText("显示 11 / 24 项").waitFor();
  await group.selectOption("all");
  await tasks.getByRole("radio", { name: /Memory sample/ }).check();
  if (evidence) await page.screenshot({ path: join(evidence, "formal-wide-light.png") });

  await page.setViewportSize({ width: 390, height: 844 });
  const content = page.locator(".dara-research-content");
  await content.evaluate(element => { element.scrollTop = 430; });
  const panel = await content.boundingBox();
  const action = tasks.getByRole("button", { name: "提交正式评测" });
  const button = await action.boundingBox();
  const quota = await tasks.getByText("本部署累计剩余 2 / 3 次", { exact: true }).boundingBox();
  assert.ok(button.y >= panel.y && button.y + button.height <= panel.y + 119);
  assert.ok(quota.y >= panel.y && quota.y + quota.height <= panel.y + 119);
  assert.ok(await tasks.getByRole("radiogroup").evaluate(el => getComputedStyle(el).overflowY === "visible"));
  assert.ok(await content.evaluate(el => el.scrollWidth <= el.clientWidth));
  if (evidence) await page.screenshot({ path: join(evidence, "formal-narrow-sticky.png") });
  await action.click();
  const confirmation = page.getByRole("dialog", { name: "确认付费运行" });
  await confirmation.getByText(/最多发起 7 次 gpt-6.2-sol/).waitFor();
  if (evidence) await page.screenshot({ path: join(evidence, "formal-narrow-confirmation.png") });
  await confirmation.press("Escape");
  await confirmation.waitFor({ state: "hidden" });
  assert.equal(await action.isEnabled(), true);
});

test("reloading formal evaluation restores an active receipt from the account without submitting again", async t => {
  const run = { ...newFormalRun("eval_reload_running"), status: "running" };
  const page = await makePage(t, "formal-active-reload", ({ path, request }) => {
    assert.equal(request.method(), "GET");
    if (path === formal + "/catalog") return { json: extendedCatalog };
    if (path === formalRuns) return { json: { items: [summary(run)] } };
    if (path === formalRuns + "/" + run.id) return { json: run };
  }, { width: 390, height: 844 });
  await page.goto(origin + formal);
  const receipt = page.getByRole("region", { name: "正式评测回执" });
  await receipt.getByText("执行中", { exact: true }).waitFor();
  await page.getByRole("button", { name: "刷新正式评测历史" }).click();
  await receipt.getByText("执行中", { exact: true }).waitFor();
  await page.reload();
  await page.getByRole("heading", { name: "今天想聊些什么？" }).waitFor();
  await page.goto(origin + formal);
  await receipt.getByText("执行中", { exact: true }).waitFor();
  await page.getByRole("link", { name: "查看当前回执" }).click();
  assert.equal(await receipt.evaluate(element => element === document.activeElement), true);
});

test("assessment scope appears once and overview filters count only runnable tasks", async t => {
  const benchmarks = extendedCatalog.benchmarks.map(card => {
    if (card.id === "appworld") return { ...card, assessment_kind: "task", mode: "sample" };
    if (card.id === "fixture-suite-0") return { ...card, assessment_kind: "pending", available: true };
    if (card.id === "fixture-suite-1") return { ...card, assessment_kind: "human", available: true };
    if (card.id === "fixture-suite-2") return { ...card, available: true };
    if (card.id === "fixture-suite-3") return { ...card, assessment_kind: "task" };
    return card;
  });
  let remaining = 1;
  const page = await makePage(t, "formal-scoring-overview", ({ path, request }) => {
    assert.equal(request.method(), "GET");
    if (path === formal + "/catalog") return { json: { ...extendedCatalog, benchmarks, run_limit: 1, runs_remaining: remaining } };
    if (path === formalRuns) return { json: { items: [] } };
  }, { width: 390, height: 844 }, { dark: true });
  await page.goto(origin + formal);
  const tasks = page.getByRole("region", { name: "评测任务" });
  const overview = page.getByRole("region", { name: "评测概览" });
  await overview.getByRole("button", { name: "可启动 5" }).waitFor();
  await overview.getByRole("button", { name: "整题评分 1" }).waitFor();
  await overview.getByRole("button", { name: "局部核验 1" }).waitFor();
  await overview.getByRole("button", { name: "待评 2" }).waitFor();
  await overview.getByText("1 项评分范围未知").waitFor();
  const appworld = tasks.locator("label").filter({ has: page.getByRole("radio", { name: /AppWorld/ }) });
  assert.equal(await appworld.getByText("预期单题评分", { exact: true }).count(), 1);
  assert.equal(await appworld.getByText(/单题样本/).count(), 0);
  await tasks.getByRole("radio", { name: /SpreadsheetBench.*单题评分/ }).waitFor();
  await tasks.getByRole("combobox", { name: "基准分组" }).selectOption("memory");
  await tasks.getByRole("searchbox").fill("memory");
  await overview.getByRole("button", { name: "待评 2" }).press("Enter");
  await tasks.getByText("显示 2 / 24 项").waitFor();
  assert.equal(await tasks.getByRole("heading").evaluate(el => el === document.activeElement), true);
  assert.equal(await tasks.getByRole("searchbox").inputValue(), "");
  await tasks.getByRole("radio", { name: /需另行评估/ }).waitFor();
  await tasks.getByRole("radio", { name: /需人工评审/ }).waitFor();
  await tasks.getByRole("button", { name: "清除可启动筛选" }).click();
  await tasks.getByText("显示 24 / 24 项").waitFor();
  remaining = 0;
  await tasks.getByRole("button", { name: "刷新可用状态" }).click();
  assert.equal(await overview.getByRole("button", { name: "可启动 0" }).isDisabled(), true);
  assert.equal(await overview.getByRole("button", { name: "待评 0" }).isDisabled(), true);
  assert.equal(await tasks.getByRole("button", { name: "提交正式评测" }).isDisabled(), true);
});

test("English dark narrow layout keeps status independent from material availability and honors an empty new catalog", async t => {
  let empty = false;
  const page = await makePage(t, "formal-en-dark", ({ path, request }) => {
    if (path === formal + "/catalog") return { json: empty ? { ...extendedCatalog, benchmarks: [] } : extendedCatalog };
    if (path === formalRuns && request.method() === "GET") return { json: { items: [] } };
    assert.notEqual(request.method(), "POST");
  }, { width: 390, height: 844 }, { locale: "en", dark: true });
  await page.goto(origin + formal);
  await page.getByRole("heading", { name: "Formal evaluation", exact: true }).waitFor();
  assert.equal(await page.locator(".dara-workspace").getAttribute("data-theme"), "dark");
  const tasks = page.getByRole("region", { name: "Benchmark tasks" });
  await tasks.getByRole("combobox", { name: "Benchmark group" }).selectOption("data");
  await tasks.getByText("11 of 24 benchmarks", { exact: true }).waitFor();
  await tasks.getByText("Inputs present", { exact: true }).waitFor();
  await tasks.getByRole("radio", { name: /SpreadsheetBench.*Cannot run/ }).waitFor();
  assert.ok(await page.locator(".dara-research-content").evaluate(element => element.scrollWidth <= element.clientWidth));
  if (evidence) await page.screenshot({ path: join(evidence, "formal-catalog-en-dark.png") });
  empty = true;
  await page.getByRole("button", { name: "Refresh formal evaluation history" }).click();
  await tasks.getByText("No tasks in this group.", { exact: true }).waitFor();
  assert.equal(await tasks.getByRole("radio").count(), 0);
  assert.equal(await tasks.getByRole("button", { name: "Submit formal evaluation" }).isDisabled(), true);
});

test("a full task ID is searchable and its confirmation stays usable in a short narrow window", async t => {
  const task = "task_079_enterprise_industry_analysis_easy_easy009/review:cross-source-check";
  const longTask = { ...sample, task, group: "data" };
  const page = await makePage(t, "formal-short-window", ({ path, request }) => {
    assert.equal(request.method(), "GET");
    if (path === formal + "/catalog") return { json: { ...extendedCatalog, benchmarks: [longTask] } };
    if (path === formalRuns) return { json: { items: [] } };
  }, { width: 390, height: 430 }, { locale: "en", dark: true });
  await page.goto(origin + formal);
  const tasks = page.getByRole("region", { name: "Benchmark tasks" });
  await tasks.getByRole("searchbox", { name: "Search benchmarks" }).fill(task);
  const radio = tasks.getByRole("radio", { name: /Memory sample/ });
  const card = tasks.locator("label").filter({ has: page.getByRole("radio", { name: /Memory sample/ }) });
  assert.equal(await card.locator("bdi").textContent(), task);
  assert.ok(await card.locator("bdi wbr").count() > 0);
  await radio.focus();
  await radio.press("Space");
  assert.equal(await radio.isChecked(), true);
  assert.equal(await radio.evaluate(el => el.matches(":focus-visible")), true);
  await tasks.getByRole("button", { name: "Submit formal evaluation" }).click();
  const confirmation = page.getByRole("dialog", { name: "Confirm paid run" });
  assert.equal(await confirmation.locator("bdi").textContent(), task);
  const confirm = confirmation.getByRole("button", { name: "Confirm paid run" });
  const box = await confirm.boundingBox();
  assert.ok(box && box.y >= 0 && box.y + box.height <= 430);
  assert.ok(await page.locator(".dara-research-content").evaluate(el => el.clientWidth >= el.scrollWidth));
  await confirmation.press("Escape");
  await confirmation.waitFor({ state: "hidden" });
  assert.equal(await radio.isChecked(), true);
});
