import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_STAGE4_WEB_ORIGIN ?? "http://127.0.0.1:5193";
const evidence = process.env.DARA_STAGE4_WEB_EVIDENCE;
const conversation = { id: "conv_recovery_fixture", kind: "project", title: "设备回归会话", project_id: "proj_fixture" };
const ordinary = { id: "conv_other_fixture", kind: "ordinary", title: "另一条会话" };
const project = { id: conversation.project_id, name: "合成项目" };
const user = { id: "msg_fixture:user", position: 1, version: 1, kind: "user", mode: "text", text: "以当前表为例看最近一次操作" };
const reply = { id: "msg_fixture:assistant", position: 2, version: 2, kind: "assistant", status: "succeeded", text: "既有合成答复" };
const base = "/conversations/" + conversation.id;
const taskId = "task_current";
const oldId = "task_old";
const operationId = "export_" + "b".repeat(32);
const revisionId = "export_" + "c".repeat(32);
const path = "/projects/" + project.id + "/sources";
const sourceId = "src_fixture_derived";
const r = value => ({ json: value });
const verdict = { verified: true, published: true, available: true };
const attempt = (task_id, status, initial = false) => ({ task_id, status, lease_attempts: 1, initial });
const input = (source_id, used_revision, current_revision) => ({ source_id, used_revision, current_revision, still_current: used_revision === current_revision });
const stage = (current_task_id, attempts, inputs) => ({ current_task_id, attempts, inputs, attempt_history_complete: true, output: verdict });
const fixed = { recipe: "column_counts@1", column: "category", source_id: "src_raw", revision: 3,
  sha256: "a".repeat(64), total_rows: 4, group_count: 2, ...verdict, output_source_id: sourceId, output_revision: 7 };
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(async () => { await browser?.close(); });

async function fixture(t, handle, { options = {}, abilities } = {}) {
  const context = await browser.newContext(options);
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  await page.addInitScript(() => sessionStorage.setItem("daraos-harness-session", "stage4-recovery-fixture"));
  await page.route("**/api/harness/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const api = url.pathname.replace("/api/harness", "");
    const response = await handle(api, url, request);
    if (response) return route.fulfill(response);
    const views = {
      "/me/session": { account_id: "stage4-recovery" },
      "/me": { nickname: "合成验收账号" },
      "/conversations": { items: [conversation, ordinary] },
      "/conversations/dara": { id: "dara_fixt", title: "Dara", kind: "dara", new_reminders: 0 },
      [base]: conversation,
      [base + "/messages"]: { items: url.searchParams.has("after") ? [] : [user, reply], after: "fixture" },
      ["/conversations/" + ordinary.id]: ordinary,
      ["/conversations/" + ordinary.id + "/messages"]: { items: [{ ...user, text: "已切换至合成会话" }] },
      "/projects": { items: [project] },
      ["/projects/" + project.id]: project,
      "/dialogue/skills": { items: [], ...(abilities ?? { dialogue_recovery: 1, device_export: 1, device_revision: 1, device_fixed_jobs: 1 }) },
    };
    if (api.endsWith("/artifacts")) return route.fulfill(r({ items: [] }));
    return route.fulfill(views[api] ? r(views[api]) : { status: 404, json: { message: "合成接口未配置" } });
  });
  return page;
}

async function capture(page, name) {
  if (evidence) await page.screenshot({ path: join(evidence, name + ".png"), animations: "disabled" });
}

test("recovery is on demand from both messages; retries reads, compares original and intermediate revisions, and clears revoked data", async t => {
  const seen = [];
  let race = true;
  let allowed = true;
  const view = {
    message_id: user.id, reply_id: reply.id, status: "succeeded", next_action: "select_current_inputs",
    ...stage(taskId, [attempt(oldId, "failed", true), attempt(taskId, "succeeded")], [input("src_intermediate", 9, 9)]),
    workflow: { phase: "analyzing", previous_message_id: null,
      transform: stage("task_transform", [attempt("task_transform", "succeeded", true)], [input("src_original", 2, 4)]),
      analysis: stage(taskId, [attempt(oldId, "failed"), attempt(taskId, "succeeded")], [input("src_intermediate", 9, 9)]) },
  };
  const page = await fixture(t, (api, url, request) => {
    if (!api.endsWith("/recovery")) return;
    seen.push([request.method(), api, url.searchParams.get("device_operation_id")]);
    if (!allowed) return { status: 404, json: { message: "撤权" } };
    if (race) { race = false; return { status: 409, json: { message: "并发变更" } }; }
    return r(view);
  });
  await page.goto(origin + "/chat/" + conversation.id);
  const controls = page.getByRole("button", { name: "查看进度与依据", exact: true });
  await controls.last().waitFor();
  assert.equal(await controls.count(), 2);
  assert.deepEqual(seen, []);
  await controls.first().click();
  const dialog = page.getByRole("dialog", { name: "进度与依据" });
  const stageDetails = dialog.getByRole("region", { name: "整理阶段（DE）", exact: true });
  await stageDetails.getByText(/本次用 版本 2 · 当前 版本 4 · 已变更/).waitFor();
  await dialog.getByRole("region", { name: "分析阶段（DA）", exact: true }).getByText(/版本 9 · 当前 版本 9 · 一致/).waitFor();
  await dialog.getByText("历史任务 · 失败").first().waitFor();
  await dialog.getByText("当前任务 · 成功").first().waitFor();
  await dialog.getByText("需要重新计算时，请在输入框选取当前版本。").waitFor();
  assert.deepEqual(seen.slice(0, 2), [["GET", base + "/messages/" + pathId(user.id) + "/recovery", null],
    ["GET", base + "/messages/" + pathId(user.id) + "/recovery", null]]);
  await capture(page, "D-进度与输入版本");
  await dialog.getByRole("button", { name: "关闭弹窗" }).click();
  await controls.last().click();
  await stageDetails.getByText(/本次用 版本 2/).waitFor();
  assert.equal(seen[2][1], base + "/messages/" + pathId(reply.id) + "/recovery");
  allowed = false;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await dialog.getByRole("alert").waitFor();
  assert.equal(await stageDetails.count(), 0);
  await dialog.getByRole("button", { name: "关闭弹窗" }).click();
  await page.goto(origin + "/chat/" + ordinary.id);
  await page.getByText("已切换至合成会话", { exact: true }).waitFor();
  assert.equal(await dialog.count(), 0);
});

const pathId = encodeURIComponent;

test("device reads retain an unknown receipt, verify answer ownership and never issue a write", async t => {
  const seen = [];
  const page = await fixture(t, (api, url, request) => {
    if (api.endsWith("/device-export-sources")) {
      seen.push([request.method(), api]);
      return r({ items: [{ artifact_id: "art_fixture", format: "txt", sha256: "d".repeat(64), size_bytes: 28 }] });
    }
    if (api.includes("/device-exports/")) {
      const id = api.split("/").at(-1);
      seen.push([request.method(), api]);
      return r(id === operationId ? { export_id: id, message_id: reply.id, status: "unknown", receipt: null } :
        { export_id: id, message_id: "different:assistant", status: "written", operation: "save_revision",
          receipt: { outcome: "written", sha256: "d".repeat(64) } });
    }
    if (api.endsWith("/recovery")) {
      seen.push([request.method(), api]);
      const id = url.searchParams.get("device_operation_id");
      return r({ ...stage(taskId, [attempt(taskId, "succeeded")], []), status: "succeeded", next_action: "open_result",
        ...(id ? { device_operation: { operation_id: id, status: "unknown", kind: "export", receipt_recorded: false, local_file_current: null } } : {}) });
    }
  }, { options: { viewport: { width: 390, height: 780 } } });
  await page.goto(origin + "/chat/" + conversation.id);
  assert.deepEqual(seen, []);
  await page.getByRole("button", { name: "设备导出与修订", exact: true }).click();
  const device = page.getByRole("dialog", { name: "设备导出与修订" });
  await device.getByText("TXT · 28 字节").waitFor();
  await device.getByLabel("设备操作 ID").fill(operationId);
  await device.getByRole("button", { name: "查询原操作" }).click();
  const result = device.getByRole("region", { name: "设备操作状态" });
  await result.getByText("请在原设备核对同一操作回执，先不要重复写入。").waitFor();
  await result.getByRole("button", { name: "重查同一回执" }).click();
  await result.getByText("请在原设备核对同一操作回执，先不要重复写入。").waitFor();
  assert.equal(seen.filter(([, api]) => api.endsWith(operationId)).length, 2);
  await capture(page, "D-窄屏未知回执");
  await device.getByLabel("设备操作 ID").fill(revisionId);
  await device.getByRole("button", { name: "查询原操作" }).click();
  await result.getByRole("alert").waitFor();
  assert.equal(await result.getByText(/保存修订版 · 已报告写入/).count(), 0);
  await device.getByRole("button", { name: "关闭弹窗" }).click();
  await page.getByRole("button", { name: "查看进度与依据", exact: true }).last().click();
  const recovery = page.getByRole("dialog", { name: "进度与依据" });
  await recovery.getByLabel("设备操作 ID").fill(operationId);
  await recovery.getByRole("button", { name: "查询原操作" }).click();
  await recovery.getByRole("region", { name: "设备回执" }).getByText("请在原设备核对同一操作回执，先不要重复写入。").waitFor();
  assert.ok(seen.every(([method]) => method === "GET"));
});

test("a fixed result opens the published revision only; stale output stays published but disappears from current actions", async t => {
  let currentRevision = 7;
  let admittedRevision = 8;
  let previewCalls = 0;
  let registrationReads = 0;
  let reads = 0;
  let latest = { ...reply, task_id: "task_fixture_fixed", fixed_job: fixed };
  const page = await fixture(t, (api, url, request) => {
    if (api.endsWith("/registration")) registrationReads++;
    if (api === base + "/messages") return r({ items: !url.searchParams.has("after") || latest.version > 2 ? [{ ...user, mode: "transform" }, latest] : [], after: "fixture" });
    if (api === path) return r({ items: [{ id: sourceId, path: "fixture.csv", revision: currentRevision, available: true }] });
    if (api === path + "/" + sourceId + "/preview") {
      assert.equal(request.method(), "POST");
      previewCalls++;
      return r({ source_id: sourceId, revision: admittedRevision, task_id: "task_fixture_preview" });
    }
    if (api === path + "/" + sourceId + "/lineage") return r({ source_id: sourceId, revision: currentRevision,
      recipe: { id: "column_counts@1" }, nodes: [{ id: "analysis", name: "列频数", output: true }] });
    if (api === "/tasks/task_fixture_preview") { reads++; return r({ status: "succeeded", result_ref: "art_fixture_preview" }); }
    if (api === "/artifacts/art_fixture_preview") { reads++; return r({ columns: ["category", "count"], rows: [["合成分类", 4]] }); }
  });
  await page.goto(origin + "/chat/" + conversation.id);
  const summary = page.getByRole("region", { name: "本机列频数作业" }).first();
  await summary.getByText("已发布", { exact: true }).waitFor();
  const open = page.getByRole("button", { name: "打开原发布版本" });
  await open.click();
  const dialog = page.getByRole("dialog", { name: "原发布版本预览" });
  await dialog.getByRole("alert").getByText(/已经换版/).waitFor();
  assert.equal(previewCalls, 1);
  assert.equal(reads, 0);
  admittedRevision = 7;
  await dialog.getByRole("button", { name: "重新读取原版本" }).click();
  await dialog.getByRole("cell", { name: "合成分类" }).waitFor();
  assert.equal(reads, 2);
  await capture(page, "D-固定作业原版本");
  await dialog.getByRole("button", { name: "查看来源" }).click();
  await dialog.getByText("column_counts@1", { exact: true }).waitFor();
  await dialog.getByRole("button", { name: "关闭弹窗" }).click();
  currentRevision = 8;
  await open.click();
  await dialog.getByRole("alert").getByText(/不可打开/).waitFor();
  assert.equal(previewCalls, 2);
  latest = { ...latest, version: 3, fixed_job: { ...fixed, available: false } };
  await dialog.waitFor({ state: "hidden" });
  assert.equal(await open.count(), 0);
  await summary.getByText("已发布", { exact: true }).waitFor();
  await summary.getByText("不可打开", { exact: true }).waitFor();
  assert.equal(registrationReads, 0);
  assert.equal(await page.getByRole("button", { name: "设备导出与修订", exact: true }).count(), 0);
});

test("old skills and unknown capability versions do not open recovery or device endpoints", async t => {
  const page = await fixture(t, api => {
    assert.ok(!api.endsWith("/recovery") && !api.includes("/device-export"));
  }, { abilities: { dialogue_recovery: 2, device_export: 2 } });
  await page.goto(origin + "/chat/" + conversation.id);
  await page.getByText(reply.text, { exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "查看进度与依据" }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "设备导出与修订" }).count(), 0);
});
