import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { createRequire } from "node:module";
import process from "node:process";
import { test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const conversation = { id: "saved-chat", title: "已有会话", kind: "ordinary", pinned: false };
const user = { id: "saved-turn:user", position: 1, version: 1, kind: "user", mode: "analysis", text: "统计本轮数据" };
const fullText="/conversations/saved-chat/messages/saved-turn:assistant/artifacts/art_fixture/view";
const reply = { id: "saved-turn:assistant", position: 1, version: 1, kind: "assistant", status: "succeeded",
  text: "这是已保存的回复。", reply_to: user.id, preview_truncated: true, full_text_url: fullText };

test("standalone data failure codes show one safe reason and one pair of existing actions", async t => {
  const browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  t.after(() => browser.close());
  const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const page = await context.newPage();
  page.setDefaultTimeout(10_000);
  const base = "/conversations/saved-chat";
  const raw = "RAW_FIXTURE_PRIVATE_PROVIDER_ERROR";
  const turns = [
    { key: "verify", mode: "analysis", code: "verification_failed", title: "结果未通过核验", hint: /核对源表/ },
    { key: "model", mode: "transform", code: "model_error", title: "模型执行出错", hint: /模型连接/ },
    { key: "budget", mode: "analysis", code: "budget_exhausted", title: "本次运行已达到预算上限", hint: /缩小数据范围/ },
    { key: "legacy", mode: "analysis" },
    { key: "unknown", mode: "analysis", code: "__proto__" },
    { key: "workflow", mode: "analysis", code: "verification_failed", workflow: "existing-flow" },
    { key: "search", mode: "text", code: "model_error", search: { phase: "failed", queries: [], sources: [] } },
    { key: "unavailable", mode: "analysis", code: "budget_exhausted", status: "unavailable" },
  ];
  const items = turns.flatMap(({ key, mode, code, title, workflow, search, status }, position) => [
    { id: key + ":user", kind: "user", position: position + 1, version: 1, text: "请求 " + key, mode, workflow_id: workflow },
    { id: key + ":assistant", kind: "assistant", position: position + 1, version: 1, reply_to: key + ":user",
      status: status ?? "failed", task_id: status === "unavailable" ? undefined : key + "-task", failure_code: code,
      text: title ? raw : undefined, search_trace: search },
  ]);
  const requests = [];
  await page.addInitScript(() => {
    sessionStorage.setItem("daraos-harness-session", "data-failure-fixture");
    localStorage.setItem("daraos-harness-theme:data-failure-fixture", "dark");
  });
  await context.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== origin) return route.abort();
    if (!url.pathname.startsWith("/api/harness/")) return route.continue();
    const path = decodeURIComponent(url.pathname.slice("/api/harness".length));
    if (path.startsWith("/tasks/") || request.method() !== "GET") requests.push([request.method(), path]);
    if (path === base + "/messages/verify:user/retry") return route.fulfill({ status: 503, json: { message: raw } });
    const records = {
      "/me/session": { account_id: "data-failure-fixture" },
      "/me": { nickname: "验收身份" },
      "/conversations": { items: [conversation] },
      [base]: conversation,
      [base + "/messages"]: { items: url.searchParams.has("after") ? [] : items, after: "cursor" },
      [base + "/data-workflows/existing-flow"]: { id: "existing-flow", phase: "failed", transform_status: "succeeded",
        transform_task_id: "prep-task", analysis_status: "failed", analysis_task_id: "workflow-task",
        analysis_error: { code: "verification_failed", message: "已有工作流失败提示" } },
      "/conversations/dara": { id: "dara-1", title: "Dara", kind: "dara", pinned: false },
      "/projects": { items: [] },
      "/dialogue/skills": { items: [] },
      "/tasks/verify-task": { status: "failed", goal: "示例分析", error: { message: raw },
        pending_approvals: [], unsettled_actions: [] },
    };
    return route.fulfill(records[path] ? { json: records[path] } : { status: 404, json: {} });
  });

  await page.goto(origin + "/chat/saved-chat");
  await page.getByText("已有工作流失败提示", { exact: true }).waitFor();
  assert.equal(await page.locator(".dara-workspace").getAttribute("data-theme"), "dark");
  assert.equal(await page.locator(".dara-data-failure").count(), 3);
  assert.equal(await page.getByText("任务失败", { exact: true }).count(), 2);
  await page.getByText("内容不可用", { exact: true }).waitFor();
  assert.equal(await page.getByText(raw, { exact: true }).count(), 0);
  assert.deepEqual(requests, []);
  for (const { key, title, hint } of turns.filter(item => item.title)) {
    const card = page.getByRole("group", { name: title, exact: true });
    await card.getByText(hint).waitFor();
    const turn = page.locator(".dara-turn").filter({ has: card });
    const details = turn.getByRole("button", { name: "任务详情", exact: true });
    const retry = turn.getByRole("button", { name: "重试", exact: true });
    assert.equal(await details.count(), 1);
    assert.equal(await retry.count(), 1);
    assert.equal((await details.boundingBox()).y, (await retry.boundingBox()).y);
    assert.ok(await card.evaluate(el => el.scrollWidth <= el.clientWidth));
    if (process.env.DARA_FAILURE_EVIDENCE) await card.screenshot({ path: join(process.env.DARA_FAILURE_EVIDENCE, key + "-failure.png") });
  }
  const verification = page.getByRole("group", { name: "结果未通过核验", exact: true });
  await verification.getByRole("button", { name: "任务详情", exact: true }).click();
  const panel = page.getByRole("dialog", { name: "任务详情", exact: true });
  await panel.getByText("结果未通过核验", { exact: true }).waitFor();
  assert.equal(await panel.getByText(raw, { exact: true }).count(), 0);
  await panel.getByRole("button", { name: "关闭弹窗" }).click();
  const [retryResponse] = await Promise.all([
    page.waitForResponse(response => response.request().method() === "POST" &&
      decodeURIComponent(new URL(response.url()).pathname).endsWith(base + "/messages/verify:user/retry")),
    verification.getByRole("button", { name: "重试", exact: true }).click(),
  ]);
  assert.equal(retryResponse.status(), 503);
  await page.getByRole("alert").filter({ hasText: "暂时无法重试，请稍后再试。" }).waitFor();
  assert.equal(await page.getByText(raw).count(), 0);
  assert.deepEqual(requests, [["GET", "/tasks/verify-task"], ["POST", base + "/messages/verify:user/retry"]]);
  await page.setViewportSize({ width: 1160, height: 880 });
  await page.getByRole("button", { name: "切换浅色" }).click();
  assert.equal(await page.locator(".dara-workspace").getAttribute("data-theme"), "light");
  if (process.env.DARA_FAILURE_EVIDENCE) await verification.screenshot({ path: join(process.env.DARA_FAILURE_EVIDENCE, "verify-light.png") });
});

test("saved results show only conclusions and let readers open bounded calculation evidence", async t => {
  const browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  t.after(() => browser.close());
  const context = await browser.newContext();
  const page = await context.newPage();
  const summary = { columns: [{ name: "seats" }], column_count: 1, row_count: 1, revision: 5, rows: [["0"]] };
  const sources = [
    { name: "整理后的表.parquet", derived: true, revision: 5 },
    { name: "原始表.csv", revision: 2, sample: { columns: ["seats"], column_count: 1, rows: [["2"], ["7"]] } },
  ];
  const nodes = [{ id: "model:capacity", name: "capacity", upstream: [], row_count: 1,
    sql: "SELECT sum(seats) AS seats FROM input" }];
  const table = page.getByRole("button", { name: "结构化表", exact: true });
  let output = summary;
  let permission = true;
  let mismatch = false;
  let savedReply = reply;
  const resultUrl = fullText.replace("art_fixture", "art_saved_result");
  const resultText = "已有产物中的正文。";
  const chartUrl = fullText.replace("art_fixture", "art_chart");
  const chart = '<!doctype html><p id="area"></p><script>document.querySelector("#area").textContent="本轮图表"</script>';
  const chartHash = "sha256:" + createHash("sha256").update(chart).digest("hex");
  const reportUrl = fullText.replace("art_fixture", "art_report");
  const report = "<!doctype html><p>本轮已核验报告</p>";
  const reportHash = "sha256:" + createHash("sha256").update(report).digest("hex");
  let previewTasks = 0;
  await page.addInitScript(() => sessionStorage.setItem("daraos-harness-session", "result-fixture"));
  await page.route("**/api/harness/**", route => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace("/api/harness", "");
    if (path.endsWith("/preview")) previewTasks++;
    if (path === chartUrl) return route.fulfill({contentType: "text/html", body: chart, headers: {"X-Content-Hash": chartHash}});
    if (path === reportUrl) return route.fulfill({ contentType: "text/html", body: report, headers: { "X-Content-Hash": reportHash } });
    if (path === resultUrl) return route.fulfill({ contentType: "text/plain; charset=utf-8", body: resultText, headers: {
      "X-Content-Hash": "sha256:" + createHash("sha256").update(resultText).digest("hex"),
    } });
    if (path === fullText) {
      const body = "完整的已投影正文。";
      if (!permission) return route.fulfill({status: 404, json: {message: "来源已不可读"}});
      return route.fulfill({ contentType: "text/plain; charset=utf-8", body, headers: {
        "X-Content-Hash": "sha256:" + createHash("sha256").update(mismatch ? "different" : body).digest("hex"),
      }});
    }
    if (path.endsWith("/artifacts")) {
      const isDetails = url.searchParams.get("evidence") === "details";
      if (isDetails && !permission) return route.fulfill({ status: 404, json: { message: "来源已不可读" } });
      return route.fulfill({ json: { items: [
        { kind: "chart", id: "art_chart", url: chartUrl, media_type: "text/html", verified_html_hash: chartHash },
        { kind: "report", id: "art_report", url: reportUrl, media_type: "text/html", verified_html_hash: reportHash },
        { kind: "result", id: "art_saved_result", url: resultUrl, media_type: "text/plain" },
      ], evidence: { sources, output, nodes: isDetails ? nodes : [], queries: [] } } });
    }
    const records = {
      "/me/session": { account_id: "test-result-owner" },
      "/me": { nickname: "验收身份" },
      "/conversations": { items: [conversation] },
      "/conversations/saved-chat": conversation,
      "/conversations/dara": { id: "dara-1", title: "Dara", kind: "dara", pinned: false },
      "/conversations/saved-chat/messages": { items: url.searchParams.has("after") ? [] : [user, savedReply], after: "cursor" },
      "/projects": { items: [] },
      "/dialogue/skills": { items: [] },
    };
    return route.fulfill(records[path] ? { json: records[path] } : { status: 404, json: {} });
  });

  await page.goto(origin + "/chat/saved-chat");
  await page.getByText(reply.text, { exact: true }).waitFor();
  assert.equal(await table.count(), 0);
  assert.equal(await page.getByRole("button", { name: "任务详情" }).count(), 0);
  assert.equal(await page.locator(".dara-answer [role=status]").count(), 0);
  await page.getByRole("button", { name: "完整正文", exact: true }).click();
  const full=page.getByRole("dialog", { name: "完整正文" });
  await full.getByText("完整的已投影正文。", { exact: true }).waitFor();
  await full.getByRole("button", { name: "关闭弹窗" }).click();
  mismatch = true;
  await page.getByRole("button", { name: "下载完整正文" }).click();
  await page.getByRole("alert").filter({hasText: "内容校验失败"}).waitFor();
  mismatch = false;
  const saved = page.waitForEvent("download");
  await page.getByRole("button", { name: "重试", exact: true }).click();
  const file = await saved;
  assert.equal(file.suggestedFilename(), "完整正文.txt");
  assert.equal(await readFile(await file.path(), "utf8"), "完整的已投影正文。");
  await page.getByRole("button", {name:"图表", exact:true}).click();
  const chartDialog = page.getByRole("dialog", {name:"图表"});
  await chartDialog.frameLocator("iframe").getByText("本轮图表", {exact:true}).waitFor();
  const viewport = page.viewportSize();
  await page.setViewportSize({ width: 390, height: 850 });
  const chartRegion = chartDialog.getByRole("region", { name: "图表预览" });
  assert.ok(await chartRegion.evaluate(el => el.scrollWidth > el.clientWidth));
  await chartRegion.focus();
  await page.keyboard.press("ArrowRight");
  await page.waitForFunction(() => document.querySelector(".dara-chart-scroll").scrollLeft > 0);
  await page.setViewportSize(viewport);
  await chartDialog.getByRole("button", {name:"关闭弹窗"}).click();
  const chartDownload = page.waitForEvent("download");
  await page.getByRole("button", {name:"下载图表"}).click();
  const folder = await mkdtemp(join(tmpdir(), "dara-chart-"));
  t.after(() => rm(folder, {recursive:true, force:true}));
  const offlineFile = join(folder, "chart.html");
  await (await chartDownload).saveAs(offlineFile);
  const offline = await page.context().newPage();
  await offline.goto(pathToFileURL(offlineFile).href);
  assert.equal(await offline.locator("script").count(), 0);
  assert.equal(await offline.locator("iframe").getAttribute("sandbox"), "allow-scripts");
  await offline.frameLocator("iframe").getByText("本轮图表", {exact:true}).waitFor();
  await offline.close();
  await page.getByRole("button", { name: "HTML 报告", exact: true }).click();
  const reportDialog = page.getByRole("dialog", { name: "HTML 报告" });
  await reportDialog.frameLocator("iframe").getByText("本轮已核验报告", { exact: true }).waitFor();
  await reportDialog.getByRole("button", { name: "关闭弹窗" }).click();
  const reportDownload = page.waitForEvent("download");
  await page.getByRole("button", { name: "下载HTML 报告" }).click();
  assert.equal((await reportDownload).suggestedFilename(), "HTML 报告.html");
  await page.getByRole("button", { name: "查看计算依据" }).click();
  const evidence = page.getByRole("dialog", { name: "计算依据" });
  await evidence.getByRole("table", { name: "整理结果表" }).getByRole("cell", { name: "0", exact: true }).waitFor();
  await evidence.getByText("原始表.csv · 版本 2").waitFor();
  await evidence.getByRole("table", { name: "原始表.csv的源表样本" }).getByRole("cell", { name: "7" }).waitFor();
  await evidence.getByText("整理 SQL").click();
  await evidence.getByText("SELECT sum(seats) AS seats FROM input").waitFor();
  await evidence.getByRole("button", { name: "关闭弹窗" }).click();
  permission = false;
  await page.getByRole("button", { name: "下载完整正文" }).click();
  await page.getByRole("alert").filter({hasText: "来源已不可读"}).waitFor();
  await page.getByRole("button", { name: "查看计算依据" }).click();
  await page.getByRole("alert").filter({hasText: "来源已不可读"}).waitFor();
  assert.equal(await evidence.count(), 0);

  permission = true;
  output = { ...summary, rows: [[null]] };
  await page.goto(origin + "/");
  await page.goto(origin + "/chat/saved-chat");
  await page.getByRole("button", { name: "查看计算依据" }).click();
  await evidence.getByRole("table", { name: "整理结果表" }).getByRole("cell", { name: "空值", exact: true }).waitFor();
  assert.equal(await table.count(), 0);

  for (const sample of [
    { ...summary, rows: [["a".repeat(64)]] },
    { ...summary, row_count_capped: true },
    { ...summary, row_count: 2, rows: [["2"], ["7"]] },
    { ...summary, row_count: 0, rows: [] },
    { ...summary, columns: ["seats", "period"], column_count: 2, rows: [["9", "2030-04"]] },
  ]) {
    output = sample;
    await page.goto(origin + "/");
    await page.goto(origin + "/chat/saved-chat");
    await page.getByRole("button", { name: "查看计算依据" }).click();
    const preview = evidence.getByRole("table", { name: "整理结果表" });
    await preview.waitFor();
    assert.equal(await evidence.getByRole("heading", { name: "计算依据", exact: true }).count(), 1);
    assert.equal(await preview.getByRole("columnheader").count(), sample.column_count);
    assert.equal(await preview.getByRole("row").count(), sample.rows.length + 1);
  }
  savedReply = { ...reply, preview_truncated: false, full_text_url: undefined };
  await page.goto(origin + "/");
  await page.goto(origin + "/chat/saved-chat");
  await page.getByText(reply.text, { exact: true }).waitFor();
  await page.getByRole("button", { name: "图表", exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: /^(下载正文|下载结果正文)$/ }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "结果正文", exact: true }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "复制回复 Markdown" }).count(), 1);

  savedReply = { ...savedReply, text: null };
  await page.goto(origin + "/");
  await page.goto(origin + "/chat/saved-chat");
  await page.getByRole("button", { name: "结果正文", exact: true }).click();
  await page.getByRole("dialog", { name: "结果正文", exact: true }).getByText(resultText, { exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "下载结果正文", exact: true, includeHidden: true }).count(), 0);
  assert.equal(previewTasks, 0);
});

test("analysis shows only server tool progress and removes it when the answer arrives", async t => {
  const browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  t.after(() => browser.close());
  const page = await browser.newPage();
  let completed = false;
  await page.addInitScript(() => sessionStorage.setItem("daraos-harness-session", "progress-fixture"));
  await page.route("**/api/harness/**", route => {
    const path = new URL(route.request().url()).pathname.replace("/api/harness", "");
    if (path === "/conversations/saved-chat/messages") {
      const beside = completed ? { ...reply, version: 2, text: "共 9 行。", preview_truncated: false, task_id: "internal-task" } : {
        ...reply, status: "running", task_id: "internal-task", text: null,
        progress: { label: "执行查询", status: "running" }, debug_reasoning: "内部草稿不得展示",
      };
      return route.fulfill({ json: { items: [user, beside], after: "cursor" } });
    }
    const records = {
      "/me/session": { account_id: "test-progress-owner" }, "/me": { nickname: "验收身份" },
      "/conversations/saved-chat": conversation, "/conversations": { items: [conversation] },
      "/conversations/dara": { id: "dara-1", title: "Dara", kind: "dara", pinned: false },
      "/projects": { items: [] }, "/dialogue/skills": { items: [] },
    };
    return route.fulfill({ json: records[path] ?? { items: [] } });
  });
  await page.goto(origin + "/chat/saved-chat");
  const visible = page.locator(".dara-answer");
  await visible.getByText(/当前步骤.*执行查询/).waitFor();
  assert.equal(await page.getByText("内部草稿不得展示").count(), 0);
  assert.equal(await page.getByRole("button", { name: "任务详情" }).count(), 0);
  completed = true;
  await visible.getByText("共 9 行。").waitFor();
  assert.equal(await visible.getByRole("status").count(), 0);
  assert.equal(await page.getByRole("button", { name: "任务详情" }).count(), 0);
  assert.equal(await page.getByText("本轮产物", { exact: true }).count(), 0);
});

test("an analysis result follows its source once and opens the saved rule on the attention page", async t => {
  const browser = await chromium.launch({executablePath: process.env.DARA_CHROMIUM});
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.addInitScript(() => sessionStorage.setItem("daraos-harness-session", "transform-fixture"));
  let state = "available", registrations = 0, attempts = 0;
  const pauseChanges = [];
  const workflow = {id:"analysis-flow", phase:"succeeded", transform_status:"succeeded", analysis_status:"succeeded",
    transform_task_id:"job", analysis_task_id:"analysis-job"};
  const watch = {id:"chain", task_id:"job", title:"已整理订单", source_names:["订单样表.csv"],
    conversation_id:"saved-chat", project_name:"验收项目", output_revision:5, progress:"current"};
  await page.route("**/api/harness/**", route => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace("/api/harness", "");
    if (path === "/data-transforms/job/register") {
      if (++attempts === 1) return route.fulfill({status:403, json:{message:"源表授权已变化，请检查来源权限。"}});
      registrations++;
      state = "active";
      return route.fulfill({status:201, json:{id:"chain"}});
    }
    if (path === "/data-transforms/job/registration") {
      if (route.request().method() === "PATCH") {
        const { paused } = route.request().postDataJSON();
        pauseChanges.push(paused);
        state = paused ? "stopped" : "active";
      }
      return route.fulfill({json:{state, can_register:state === "available", can_stop:state === "active", output_revision:5}});
    }
    const records = {
      "/me/session": {account_id:"transform"}, "/me": {nickname:"验收身份"},
      "/conversations": {items:[conversation]}, "/conversations/saved-chat": conversation,
      "/conversations/dara": {id:"dara", kind:"dara", title:"Dara"},
      "/conversations/saved-chat/data-workflows/analysis-flow": workflow,
      "/conversations/saved-chat/messages": {items:url.searchParams.has("after") ? [] : [
        {...user, workflow_id:workflow.id}, {...reply, task_id:"analysis-job", preview_truncated:false}], after:"cursor"},
      "/me/transform-watches": {items:state === "available" ? [] : [{...watch, paused:state === "stopped"}]},
      "/me/web-watches": {items:[], allowed_intervals:[], can_schedule:false},
      "/suggestions": [],
    };
    return route.fulfill({json:records[path] ?? {items:[]}});
  });
  await page.goto(origin + "/chat/saved-chat");
  const artifacts = page.getByRole("region", {name:"本轮产物", exact:true});
  const follow = artifacts.getByRole("button", {name:"关注", exact:true});
  const followed = artifacts.getByRole("link", {name:"已关注", exact:true});
  await follow.click();
  await artifacts.getByRole("alert").getByText(/源表授权已变化/).waitFor();
  assert.equal(await followed.count(), 0);
  await follow.click();
  await followed.waitFor();
  await page.reload();
  await page.goto(origin + "/chat/saved-chat");
  await followed.click();
  await page.waitForURL(url => url.pathname === "/watches" && url.searchParams.get("transform") === "job");
  const section = page.getByRole("region", {name:"源表关注", exact:true});
  const rule = section.getByRole("article", {name:"已整理订单", exact:true});
  await rule.getByText("源表 订单样表.csv", {exact:true}).waitFor();
  await section.getByText(/源表有新版本时.*按原步骤重新整理/).waitFor();
  assert.equal(await rule.getAttribute("data-selected"), "true");
  await rule.getByRole("button", {name:"暂停", exact:true}).click();
  await rule.getByText("已暂停", {exact:true}).waitFor();
  await rule.getByRole("link", {name:"查看原对话", exact:true}).click();
  await followed.waitFor();
  await artifacts.getByText("已暂停", {exact:true}).waitFor();
  await page.getByRole("link", {name:"定时任务", exact:true}).click();
  await page.getByRole("link", {name:"管理数据与网页关注", exact:true}).click();
  await rule.getByRole("button", {name:"恢复", exact:true}).click();
  await rule.getByText("已启用", {exact:true}).waitFor();
  assert.deepEqual(pauseChanges, [true, false]);
  assert.equal(attempts, 2);
  assert.equal(registrations, 1);
});
