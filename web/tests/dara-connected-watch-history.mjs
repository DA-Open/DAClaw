import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";
import process from "node:process";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const evidence = process.env.DARA_WATCH_HISTORY_EVIDENCE;
const token = "watch-history-browser-fixture";
const watches = [
  { id: "watch-sales", goal: "合成销售指标", paused: false },
  { id: "watch-margin", goal: "合成毛利指标", paused: true },
];
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(async () => { await browser?.close(); });

async function fixture(t, viewport, fetchHistory, digestRoute) {
  const context = await browser.newContext({ viewport, timezoneId: "Asia/Shanghai" });
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  const histories = [];
  await page.addInitScript(value => sessionStorage.setItem("daraos-harness-session", value), token);
  await context.route("**/api/harness/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace("/api/harness", "");
    if (path === "/auth/feishu/session") return route.fulfill({ json: { enabled: false, remembered: false } });
    assert.equal(request.headers().authorization, "Bearer " + token);
    if (digestRoute && path.startsWith("/subscriptions/watch-sales/")) {
      return route.fulfill(digestRoute(path, request));
    }
    assert.equal(request.method(), "GET", "the history workflow must not trigger a write or a check");
    if (path.startsWith("/subscriptions/")) {
      assert.deepEqual([...url.searchParams], [["view", "summary"], ["limit", "12"]]);
      const id = path.match(/^\/subscriptions\/(watch-sales|watch-margin)\/decisions$/)?.[1];
      assert.ok(id, "only the selected subscription's decision endpoint may be read");
      histories.push(id);
      return route.fulfill(fetchHistory(id, histories.length));
    }
    const records = {
      "/me/session": { account_id: "synthetic-watch-account" },
      "/me": { nickname: "验收身份" },
      "/conversations": { items: [] },
      "/conversations/dara": { id: "dara", title: "Dara", kind: "dara", pinned: false },
      "/projects": { items: [] },
      "/dialogue/skills": { items: [] },
      "/me/watches": { items: watches },
      "/memories": { items: [] },
      "/suggestions": [],
    };
    return route.fulfill(records[path] ? { json: records[path] } : { status: 404 });
  });
  await page.goto(origin + "/settings");
  return { page, histories };
}

function watchRow(settings, title) {
  return settings.getByRole("region", { name: "数据关注" }).locator(".dara-settings-group-items > .dara-settings-row")
    .filter({ hasText: title });
}

test("silent digest feedback marks and clears only the eligible decision at its current version", async t => {
  const writes = [];
  const { page } = await fixture(t, { width: 904, height: 881 }, undefined, (path, request) => {
    if (request.method() === "GET") {
      assert.equal(path, "/subscriptions/watch-sales/silent-digest");
      return { json: { enabled: true, model_silent: [{ task_id: "eligible", summary: "销售波动", can_mark_missed_alert: true,
        feedback_version: writes.length, feedback_reason: writes.length === 1 ? "missed_alert" : null }],
        suppressed: [{ task_id: "quiet", suppressed_by: "quiet_hours" }] } };
    }
    assert.equal(path, "/subscriptions/watch-sales/decisions/eligible/label");
    writes.push(request.postDataJSON());
    return { json: {} };
  });
  const settings = page.getByRole("dialog", { name: "设置" });
  await settings.getByRole("button", { name: "关注", exact: true }).click();
  const row = watchRow(settings, watches[0].goal);
  await row.getByRole("button", { name: "管理", exact: true }).click();
  await row.getByRole("button", { name: "查看静默摘要" }).click();
  await row.getByText("处于免打扰时段").waitFor();
  assert.deepEqual(writes, []);
  await row.getByRole("button", { name: "这次应该提醒我" }).click();
  await row.getByRole("button", { name: "撤销漏报标记" }).click();
  await row.getByRole("button", { name: "这次应该提醒我" }).waitFor();
  assert.deepEqual(writes, [
    { label: "not_useful", feedback_reason: "missed_alert", expected_feedback_version: 0 },
    { clear_feedback: true, expected_feedback_version: 1 },
  ]);
});

test("check history is read-only, scoped to the selected watch, and closes without another request", async t => {
  const { page, histories } = await fixture(t, { width: 904, height: 881 }, id => ({ json: {
    items: id === "watch-sales" ? [
      { at: "2026-12-10T07:15:00Z", decision: "admit", reason: "source_changed", input_snapshot: "hidden-snapshot" },
      { at: "2026-12-09T03:52:48Z", decision: "skip", reason: "unchanged_source" },
      { at: "2026-12-08T03:30:00Z", decision: "defer", reason: "subscription_busy" },
      { at: "2026-12-07T03:30:00Z", decision: "skip", reason: "internal-future-reason" },
    ] : [],
  }}));
  const settings = page.getByRole("dialog", { name: "设置" });
  await settings.getByRole("button", { name: "关注", exact: true }).click();
  const sales = watchRow(settings, watches[0].goal);
  const margin = watchRow(settings, watches[1].goal);
  await sales.getByRole("button", { name: "管理", exact: true }).click();
  const salesToggle = sales.getByRole("button", { name: "查看检查记录", exact: true });
  await salesToggle.waitFor();
  assert.deepEqual(histories, []);
  await salesToggle.click();
  const history = sales.getByRole("region", { name: "合成销售指标的检查记录" });
  await history.getByText("来源版本有变化").waitFor();
  assert.deepEqual(await history.locator("time").evaluateAll(nodes => nodes.map(node => node.dateTime)), [
    "2026-12-10T07:15:00.000Z", "2026-12-09T03:52:48.000Z", "2026-12-08T03:30:00.000Z", "2026-12-07T03:30:00.000Z",
  ]);
  assert.deepEqual(await history.locator(".dara-watch-history-decision").allTextContents(), ["已安排", "跳过", "推迟", "跳过"]);
  await history.getByText("来源版本没有变化").waitFor();
  await history.getByText("已有检查任务在进行").waitFor();
  await history.getByText("无可显示原因").waitFor();
  assert.doesNotMatch(await history.innerText(), /hidden-snapshot|internal-future-reason|source_changed/);
  assert.deepEqual(histories, ["watch-sales"]);
  if (evidence) await page.screenshot({ path: evidence + "/关注检查记录-904.png", animations: "disabled" });

  await margin.getByRole("button", { name: "管理", exact: true }).click();
  await margin.getByRole("button", { name: "查看检查记录", exact: true }).click();
  await history.waitFor({ state: "hidden" });
  const empty = margin.getByRole("region", { name: "合成毛利指标的检查记录" });
  await empty.getByText("暂无检查记录。").waitFor();
  await margin.getByRole("button", { name: "关闭检查记录", exact: true }).click();
  await empty.waitFor({ state: "hidden" });
  assert.deepEqual(histories, ["watch-sales", "watch-margin"]);
});

test("watch history handles retryable and unavailable results without exposing raw errors", async t => {
  const { page, histories } = await fixture(t, { width: 390, height: 844 }, (id, count) => {
    if (id === "watch-margin") return { status: 404, json: { error: { message: "internal-unknown-watch" } } };
    if (count === 1) return { status: 503, json: { error: { message: "internal-service-unavailable" } } };
    return { json: { items: [{ at: "2026-12-10T07:15:00Z", decision: "defer", reason: "upstream_transform_pending" }] } };
  });
  const settings = page.getByRole("dialog", { name: "设置" });
  await settings.getByRole("button", { name: "关注", exact: true }).click();
  const sales = watchRow(settings, watches[0].goal);
  await sales.getByRole("button", { name: "管理", exact: true }).click();
  await sales.getByRole("button", { name: "查看检查记录", exact: true }).click();
  const history = sales.getByRole("region", { name: "合成销售指标的检查记录" });
  await history.getByRole("alert").getByText("无法加载检查记录。").waitFor();
  assert.equal(await history.getByText("internal-service-unavailable").count(), 0);
  await history.getByRole("button", { name: "重试", exact: true }).click();
  await history.getByText("等待上游清洗完成").waitFor();
  const box = await history.boundingBox();
  assert.ok(box.x >= 0 && box.x + box.width <= 390);
  if (evidence) await page.screenshot({ path: evidence + "/关注检查记录-390.png", animations: "disabled" });
  const margin = watchRow(settings, watches[1].goal);
  await margin.getByRole("button", { name: "管理", exact: true }).click();
  await margin.getByRole("button", { name: "查看检查记录", exact: true }).click();
  const unavailable = margin.getByRole("region", { name: "合成毛利指标的检查记录" });
  await unavailable.getByRole("alert").getByText("这项关注的检查记录暂不可用。").waitFor();
  assert.equal(await unavailable.getByText("internal-unknown-watch").count(), 0);
  assert.equal(await unavailable.getByRole("button", { name: "重试", exact: true }).count(), 0);
  assert.deepEqual(histories, ["watch-sales", "watch-sales", "watch-margin"]);
});
