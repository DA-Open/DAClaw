import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { join } from "node:path";
import process from "node:process";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const token = "browser-stability-fixture";
async function dropOnComposer(page, files) {
  const dataTransfer = await page.evaluateHandle(entries => {
    const transfer = new DataTransfer();
    for (const [name, body] of entries) transfer.items.add(new File([body], name));
    return transfer;
  }, files);
  try {
    const editor = page.getByRole("textbox", { name: "消息" });
    await editor.dispatchEvent("dragenter", { dataTransfer });
    assert.equal(await page.locator("form.dara-composer").getAttribute("data-file-drag"), "true");
    await editor.dispatchEvent("dragover", { dataTransfer });
    await editor.dispatchEvent("drop", { dataTransfer });
    assert.equal(await page.locator("form.dara-composer").getAttribute("data-file-drag"), "false");
  } finally { await dataTransfer.dispose(); }
}
const account = { nickname: "验收身份", use_memory: true, proactive_paused: false, scope_paused: false, global_paused: false };
const ordinary = { id: "ordinary-1", title: "联网验收对话", kind: "ordinary", pinned: false };
const dara = { id: "dara-1", title: "Dara", kind: "dara", pinned: false, new_reminders: 0 };
const project = { id: "project-1", name: "验收项目", pinned: false };
const loaded = { id: "history-1", position: 1, version: 1, kind: "assistant", status: "succeeded", text: "已从服务读取的历史" };
const delta = { id: "history-2", position: 2, version: 2, kind: "assistant", status: "succeeded", text: "刚恢复连接收到的新消息" };
let browser;

before(async () => { browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM }); });
after(async () => { await browser?.close(); });

async function fixture(t, handling = () => undefined) {
  const context = await browser.newContext();
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  await page.addInitScript(value => {
    if (!sessionStorage.getItem("dara-stability-visited")) {
      sessionStorage.setItem("dara-stability-visited", "1");
      sessionStorage.setItem("daraos-harness-session", value);
    }
  }, token);
  await page.route("**/api/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/api\/harness(?=\/)/, "");
    if (url.pathname === path) {
      return route.fulfill({ status: 409, json: { message: "验收浏览器不应请求旧版 API。" } });
    }
    if (request.headers().authorization !== "Bearer " + token) {
      return route.fulfill({ status: 401, json: { message: "缺少验收令牌。" } });
    }
    const result = await handling({ path, url, request });
    if (result) return route.fulfill(result);
    const views = {
      "/me/session": { account_id: "browser-stability-account" },
      "/me": account,
      "/conversations": { items: [ordinary] },
      "/conversations/dara": dara,
      "/conversations/ordinary-1": ordinary,
      "/conversations/dara-1": dara,
      "/conversations/ordinary-1/messages": { items: url.searchParams.has("after") ? [] : [loaded], after: "cursor-1" },
      "/conversations/dara-1/messages": { items: [], after: "cursor-dara" },
      "/projects": { items: [project] },
      "/projects/project-1": project,
      "/projects/project-1/sources": { items: [] },
      "/projects/project-1/available-sources": { items: [] },
      "/dialogue/skills": { items: [] },
    };
    if (path === "/research/leaderboard") return route.fulfill({ status: 503, json: { message: "评测暂时不可用。" } });
    if (path.endsWith("/artifacts")) return route.fulfill({ json: { items: [] } });
    if (views[path]) return route.fulfill({ json: views[path] });
    return route.fulfill({ status: 404, json: { message: "验收夹具未配置此路由。" } });
  });
  return page;
}

test("retry reconnects a direct link and browser reload restores the signed-in homepage", async t => {
  let offline = true;
  const page = await fixture(t, ({ path }) => offline && path === "/me/session"
    ? { status: 503, json: { message: "验收服务暂时不可用。" } } : undefined);
  await page.goto(origin + "/chat/ordinary-1");
  await page.getByRole("alert").getByText("验收服务暂时不可用。").waitFor();
  assert.equal(await page.getByLabel("Harness 访问令牌").inputValue(), "");
  offline = false;
  await page.getByRole("button", { name: "重试连接" }).click();
  await page.getByText(loaded.text).waitFor();
  assert.equal(new URL(page.url()).pathname, "/chat/ordinary-1");
  await page.reload();
  await page.getByRole("heading", { name: "今天想聊些什么？" }).waitFor();
  assert.equal(new URL(page.url()).pathname, "/");
  assert.equal(await page.getByLabel("Harness 访问令牌").count(), 0);
  await page.goto(origin + "/chat/ordinary-1");
  await page.getByText(loaded.text).waitFor();
});

test("expired cached credentials are removed instead of retried as an outage", async t => {
  const page = await fixture(t, ({ path }) => path === "/me/session"
    ? { status: 401, json: { message: "验收令牌已失效。" } } : undefined);
  await page.goto(origin + "/");
  await page.getByRole("alert").getByText("验收令牌已失效。").waitFor();
  assert.equal(await page.evaluate(() => sessionStorage.getItem("daraos-harness-session")), null);
  assert.equal(await page.getByRole("button", { name: "重试连接" }).count(), 0);
});

test("task details resume with existing inputs and poll until cancellation actually finishes", async t => {
  let status = "waiting";
  const task = "/tasks/check-task";
  const page = await fixture(t, ({ path, request, url }) => {
    if (path === "/conversations/ordinary-1/messages" && !url.searchParams.has("after"))
      return { json: { items: [{ ...loaded, task_id: "check-task" }], after: "cursor-1" } };
    if (path === task) return { json: { goal: "整理订单", status, wait_condition: status === "waiting" ? "input" : null,
      cancel_requested: status === "cancelling", version: 2, pending_approvals: [], unsettled_actions: [] } };
    if (path === task + "/resume") {
      assert.deepEqual(request.postDataJSON(), { expected_version: 2, input_refs: [] });
      status = "running";
      return { json: {} };
    }
    if (path === task + "/cancel") { status = "cancelling"; return { json: {} }; }
    if (path === task + "/trace") return { json: { steps: [{ type: "tool_action", tool: "data.query", t: 1.25, result_ref: "private-ref" }] } };
  });
  await page.goto(origin + "/chat/ordinary-1");
  await page.getByRole("button", { name: "任务详情" }).click();
  const dialog = page.getByRole("dialog", { name: "任务详情" });
  await dialog.getByText("等待补充输入").waitFor();
  await dialog.getByRole("button", { name: "用现有输入继续" }).click();
  await dialog.getByText("正在执行").waitFor();
  await dialog.getByRole("button", { name: "查看执行记录" }).click();
  await dialog.getByText(/调用工具 data.query/).waitFor();
  assert.doesNotMatch(await dialog.innerText(), /private-ref/);
  page.once("dialog", prompt => prompt.accept());
  await dialog.getByRole("button", { name: "取消任务" }).click();
  await dialog.getByText("已请求取消，等待任务停止").waitFor();
  status = "cancelled";
  await dialog.getByText("已停止", { exact: true }).waitFor();
  assert.equal(await dialog.getByRole("button", { name: "取消任务" }).count(), 0);
});

test("sidebar and timeline recover independently without clearing history or unsent input", async t => {
  let navOffline = true;
  let history = "initial";
  const page = await fixture(t, ({ path, url }) => {
    if (navOffline && path === "/projects") return { status: 503, json: { message: "项目暂时无法读取。" } };
    if (path !== "/conversations/ordinary-1/messages" || !url.searchParams.has("after")) return;
    if (history === "offline") return { status: 503, json: { message: "时间线暂时无法读取。" } };
    if (history === "recovered") return { json: { items: [delta], after: "cursor-2" } };
  });
  await page.goto(origin + "/chat/ordinary-1");
  await page.getByText(loaded.text).waitFor();
  const composer = page.getByRole("textbox", { name: "消息" });
  await composer.fill("此处草稿保持原样");
  navOffline = false;
  await page.getByRole("button", { name: "重试加载侧栏" }).click();
  await page.getByRole("button", { name: project.name, exact: true }).waitFor();
  history = "offline";
  await page.getByRole("alert").getByText(/时间线暂时无法读取/).waitFor();
  assert.equal(await composer.inputValue(), "此处草稿保持原样");
  assert.equal(await page.getByText(loaded.text).count(), 1);
  history = "recovered";
  await page.getByText(delta.text).waitFor();
  assert.equal(await composer.inputValue(), "此处草稿保持原样");
  assert.equal(await page.getByText(loaded.text).count(), 1);
});

test("a failed message keeps its draft and resends with the original idempotency key", async t => {
  const deliveries = [];
  let clean = false;
  const message = "保留草稿后重试这条消息";
  const page = await fixture(t, ({ path, url, request }) => {
    if (path !== "/conversations/ordinary-1/messages") return;
    if (request.method() === "POST") {
      deliveries.push({ key: request.headers()["idempotency-key"], body: request.postDataJSON() });
      if (deliveries.length === 1) return { status: 503, json: { message: "发送响应暂不可用。" } };
      clean = true;
      return { status: 202, json: { message_id: "sent-2", reply_id: "history-2" } };
    }
    if (clean && url.searchParams.has("after")) {
      return { json: { items: [{ id: "sent-2", position: 2, version: 2, kind: "user", text: message }], after: "cursor-2" } };
    }
  });
  await page.goto(origin + "/chat/ordinary-1");
  await page.getByText(loaded.text).waitFor();
  const composer = page.getByRole("textbox", { name: "消息" });
  const send = page.getByRole("button", { name: "发送" });
  await composer.fill(message);
  await send.click();
  await page.getByRole("alert").getByText(/发送响应暂不可用/).waitFor();
  assert.equal(await composer.inputValue(), message);
  assert.equal(await page.getByText(loaded.text).count(), 1);
  await send.click();
  await page.getByText(message, { exact: true }).waitFor();
  assert.equal(await composer.inputValue(), "");
  assert.equal(deliveries.length, 2);
  assert.ok(deliveries[0].key);
  assert.deepEqual(deliveries[0], deliveries[1]);
});

test("Dara keeps the draft and enables sending when its permanent conversation is ready", async t => {
  let release;
  const pendingDara = new Promise(resolve => { release = resolve; });
  t.after(release);
  const sent = [];
  const page = await fixture(t, async ({ path, request }) => {
    if (path === "/conversations/dara") await pendingDara;
    if (path === "/conversations/dara-1/messages" && request.method() === "POST") {
      sent.push(request.postDataJSON().text);
      return { status: 202, json: { message_id: "dara-sent-1", reply_id: "dara-reply-1" } };
    }
  });
  await page.goto(origin + "/chat/dara");
  const composer = page.getByRole("textbox", { name: "消息" });
  const send = page.getByRole("button", { name: "发送" });
  const draft = "Dara 会话加载前输入的草稿";
  await composer.fill(draft);
  assert.equal(await send.isDisabled(), true);
  await composer.press("Enter");
  assert.equal(await composer.inputValue(), draft);
  assert.deepEqual(sent, []);
  release();
  const accepted = page.waitForResponse(response =>
    response.url().endsWith("/conversations/dara-1/messages") && response.request().method() === "POST");
  await send.click();
  assert.equal((await accepted).status(), 202);
  assert.deepEqual(sent, [draft]);
});

test("Dara keeps its draft and selected attachments across skills, cancellation and upload retry", async t => {
  const uploads = [];
  const flows = [];
  const page = await fixture(t, ({ path, url, request }) => {
    if (path === "/dialogue/skills") return { json: { items: [
      { id: "table_analysis", label: "表格分析", mode: "analysis", enabled: true },
      { id: "data_transform", label: "数据整理", mode: "transform", enabled: true },
      { id: "image_read", label: "图片解读", mode: "text", enabled: true },
    ] } };
    if (path === "/conversations/dara-1/attachments") {
      uploads.push({ filename: url.searchParams.get("filename"), key: request.headers()["idempotency-key"] });
      return uploads.length === 1
        ? { status: 503, json: { message: "文件服务暂不可用。" } }
        : { status: 201, json: { id: url.searchParams.get("filename") } };
    }
    if (path === "/conversations/dara-1/data-workflows") {
      flows.push(request.postDataJSON());
      return { status: 202, json: { id: "flow-1" } };
    }
  });
  await page.setViewportSize({ width: 320, height: 760 });
  await page.goto(origin + "/chat/dara");
  const composer = page.getByRole("textbox", { name: "消息" });
  const attachments = page.getByRole("button", { name: "添加附件" });
  const expert = page.getByRole("button", { name: "数据专家", exact: true });
  const question = "检查已选择的附件";
  await expert.waitFor();
  assert.equal(await page.getByRole("button", { name: "数据整理", exact: true }).count(), 0);
  await composer.fill(question);
  const selectFile = async (label, file) => {
    await attachments.click();
    const menu = page.getByRole("dialog", { name: "添加附件" });
    await menu.getByRole("region", { name: "插件" }).waitFor();
    assert.equal(await menu.getByRole("button", { name: "选择项目数据表" }).count(), 0);
    const choosing = page.waitForEvent("filechooser");
    await menu.getByRole("button", { name: label }).click();
    await (await choosing).setFiles(file);
  };
  await dropOnComposer(page, [["seats.csv", "seats\n7\n"], ["customers.csv", "customer\n1\n"]]);
  await page.getByRole("button", { name: "移除 seats.csv" }).waitFor();
  await selectFile("选择本机图片", { name: "map.png", mimeType: "image/png", buffer: Buffer.from("fixture") });
  await page.getByRole("button", { name: "移除 map.png" }).waitFor();
  assert.equal(await page.locator('[aria-label="seats.csv"]').getAttribute("data-active"), "false");
  assert.equal(await page.locator('[aria-label="map.png"]').getAttribute("data-active"), "true");

  const more = page.getByRole("button", { name: "更多技能" });
  await more.click();
  const skills = page.getByRole("dialog", { name: "更多技能" });
  const search = skills.getByRole("searchbox", { name: "搜索技能" });
  assert.equal(await skills.getByRole("button", { name: /数据整理/ }).count(), 0);
  await search.fill("不存在的技能");
  await skills.getByText("没有匹配的技能。").waitFor();
  await search.press("Escape");
  await skills.waitFor({ state: "hidden" });
  await more.click();
  await search.fill("表格");
  await skills.getByRole("button", { name: /表格分析/ }).click();
  assert.equal(await page.locator('[aria-label="seats.csv"]').getAttribute("data-active"), "true");
  assert.equal(await page.locator('[aria-label="map.png"]').getAttribute("data-active"), "false");
  await attachments.click();
  await page.getByRole("dialog", { name: "添加附件" }).press("Escape");
  await page.getByRole("dialog", { name: "添加附件" }).waitFor({ state: "hidden" });
  assert.equal(await composer.inputValue(), question);
  await expert.click();
  const send = page.getByRole("button", { name: "发送" });
  await send.click();
  await page.getByRole("alert").getByText(/有附件上传失败/).waitFor();
  assert.equal(flows.length, 0);
  await page.getByLabel("customers.csv", { exact: true }).getByText("已上传").waitFor();
  await page.getByRole("button", { name: "重试上传" }).click();
  await page.getByLabel("seats.csv", { exact: true }).getByText("已上传").waitFor();
  assert.equal(flows.length, 0);
  assert.equal(await composer.inputValue(), question);
  assert.equal(await page.getByRole("button", { name: "移除 seats.csv" }).count(), 1);
  const accepted = page.waitForResponse(response => response.url().endsWith("/conversations/dara-1/data-workflows"));
  await send.click();
  assert.equal((await accepted).status(), 202);
  assert.deepEqual(uploads.map(upload => upload.filename), ["seats.csv", "customers.csv", "seats.csv"]);
  assert.ok(uploads[0].key);
  assert.notEqual(uploads[1].key, uploads[0].key);
  assert.equal(uploads[2].key, uploads[0].key);
  assert.deepEqual(flows.map(flow => flow.attachment_ids), [["seats.csv", "customers.csv"]]);
  assert.ok(flows[0].transform.includes(question));
  assert.equal(flows[0].analysis, question);
  await page.getByRole("button", { name: "移除 seats.csv" }).waitFor({ state: "hidden" });
  await page.getByRole("button", { name: "移除 map.png" }).waitFor();
});

test("the homepage toolbar keeps web search and keyboard controls usable in a narrow dark window", async t => {
  const posts = [];
  const page = await fixture(t, ({ path, request }) => {
    if (path === "/dialogue/skills") return { json: { items: [
      { id: "table_analysis", label: "表格分析", mode: "analysis", enabled: true },
      { id: "data_transform", label: "数据整理", mode: "transform", enabled: true },
      { id: "charts", label: "图表展示", mode: "analysis", enabled: true },
      { id: "image_read", label: "图片解读", mode: "text", enabled: true },
      { id: "web_search", label: "网页搜索", mode: "text", enabled: true },
    ] } };
    if (request.method() === "POST") posts.push(path);
  });
  const evidence = process.env.DARA_FORMAL_EVIDENCE;
  await page.setViewportSize({ width: 1366, height: 920 });
  await page.goto(origin + "/");
  await page.getByRole("heading", { name: "今天想聊些什么？" }).waitFor();
  await page.getByRole("button", { name: "网页搜索", exact: true }).waitFor();
  if (evidence) await page.screenshot({ path: join(evidence, "home-wide-light.png") });
  await page.setViewportSize({ width: 320, height: 760 });
  await page.getByRole("button", { name: "切换深色" }).click();
  const workspace = page.locator(".dara-workspace");
  assert.equal(await workspace.getAttribute("data-theme"), "dark");
  assert.equal(await page.getByRole("button", { name: "网页搜索", exact: true }).isVisible(), false);
  const editor = page.getByRole("textbox", { name: "消息" });
  await editor.fill("保留这条草稿");
  await editor.dispatchEvent("keydown", { key: "Enter", isComposing: true });
  assert.equal(await editor.inputValue(), "保留这条草稿");
  assert.deepEqual(posts, []);
  const add = page.getByRole("button", { name: "添加附件" });
  await editor.press("Tab");
  assert.equal(await add.evaluate(el => el === document.activeElement), true);
  await add.press("Enter");
  const attachments = page.getByRole("dialog", { name: "添加附件" });
  await attachments.getByRole("button", { name: "引用文本文件" }).waitFor();
  if (evidence) await page.screenshot({ path: join(evidence, "home-narrow-attachments-dark.png") });
  await attachments.press("Escape");
  assert.equal(await add.evaluate(el => el === document.activeElement), true);
  await page.getByRole("button", { name: "更多技能" }).click();
  const more = page.getByRole("dialog", { name: "更多技能" });
  await more.getByRole("searchbox").fill("网页");
  await more.getByRole("button", { name: /网页搜索/ }).click();
  await page.getByRole("button", { name: "清除已选技能" }).getByText("网页搜索").waitFor();
  assert.equal(await editor.inputValue(), "保留这条草稿");
  assert.ok(await page.locator(".dara-compose-actions").evaluate(el => el.scrollWidth <= el.clientWidth));
  assert.deepEqual(posts, []);
  if (evidence) await page.screenshot({ path: join(evidence, "home-narrow-dark.png") });
});

test("connected direct links resolve on navigation and browser reload replaces them with the homepage", async t => {
  const page = await fixture(t);
  const pages = [
    ["/", () => page.getByRole("heading", { name: "今天想聊些什么？" })],
    ["/?skill=data#example", () => page.getByRole("heading", { name: "今天想聊些什么？" }), "/"],
    ["/chat/dara", () => page.locator('.dara-workspace[data-route="dara"]')],
    ["/chat/ordinary-1", () => page.getByText(loaded.text)],
    ["/projects", () => page.getByRole("dialog", { name: /项目/ })],
    ["/projects/project-1", () => page.getByRole("dialog", { name: /项目|验收项目/ })],
    ["/settings", () => page.getByRole("dialog", { name: /设置/ })],
    ["/skills", () => page.getByRole("dialog", { name: /技能/ })],
    ["/research", () => page.getByRole("heading", { name: "评测成绩" }), "/research/evaluations"],
    ["/research/evaluations/formal", () => page.getByRole("heading", { name: "评测成绩" })],
    ["/research/leaderboard", () => page.locator(".dara-research-offline")],
    ["/research/synthesis", () => page.getByRole("button", { name: "开始合成" })],
  ];
  for (const [path, locator, expected = path] of pages) {
    const response = await page.goto(origin + path);
    assert.equal(response?.status(), 200, path);
    await locator().waitFor();
    assert.equal(new URL(page.url()).pathname, expected);
    await page.reload();
    await pages[0][1]().waitFor();
    assert.equal(page.url(), origin + "/");
    assert.equal(await page.evaluate(() => performance.getEntriesByType("navigation")[0].type), "reload");
  }
});


test("SPA history and browser reload keep Dara and ordinary drafts separate", async t => {
  const page = await fixture(t);
  await page.goto(origin + "/chat/ordinary-1");
  await page.getByText(loaded.text).waitFor();
  const editor = page.getByRole("textbox", { name: "消息" });
  await editor.fill("普通对话的合成草稿");
  await page.waitForFunction(() => Object.values(sessionStorage).some(value => value.includes("普通对话的合成草稿")));
  await page.getByRole("link", { name: "DaraOS 首页" }).click();
  await page.getByRole("heading", { name: "今天想聊些什么？" }).waitFor();
  await page.goBack();
  await page.getByText(loaded.text).waitFor();
  assert.equal(await editor.inputValue(), "普通对话的合成草稿");
  await page.goForward();
  await page.getByRole("heading", { name: "今天想聊些什么？" }).waitFor();

  await page.goto(origin + "/chat/dara");
  await page.locator('.dara-workspace[data-route="dara"]').waitFor();
  await editor.fill("常驻 Dara 的合成草稿");
  await page.waitForFunction(() => Object.values(sessionStorage).some(value => value.includes("常驻 Dara 的合成草稿")));
  await page.reload();
  await page.getByRole("heading", { name: "今天想聊些什么？" }).waitFor();
  assert.equal(await editor.inputValue(), "");
  await page.goto(origin + "/chat/dara");
  await page.locator('.dara-workspace[data-route="dara"]').waitFor();
  await page.waitForFunction(() => document.querySelector("textarea[aria-label='消息']")?.value === "常驻 Dara 的合成草稿");
  await page.goto(origin + "/chat/ordinary-1");
  await page.getByText(loaded.text).waitFor();
  await page.waitForFunction(() => document.querySelector("textarea[aria-label='消息']")?.value === "普通对话的合成草稿");
});


test("reopened chat previews the original message input and checks access again", async t => {
  const input = { id: "source-1", name: "orders.csv", media: "table", revision: 1 };
  const original = { id: "entry1:user", position: 1, version: 1, kind: "user", mode: "analysis",
    text: "合计订单", inputs: [input] };
  const tablePath = "/conversations/ordinary-1/messages/entry1%3Auser/inputs/source-1";
  let allowed = true;
  const attempts = [];
  let unavailable = true;
  const raw = String.raw`cannot connect C:\Users\qa\hash.csv: local data process exited (1) Traceback task_internal`;
  const page = await fixture(t, ({ path, url, request }) => {
    if (path === "/conversations/ordinary-1/messages") return { json: { items: url.searchParams.has("after") ? [] : [original] } };
    if (path === tablePath + "/preview") {
      const operation = request.headers()["idempotency-key"];
      attempts.push(operation);
      return allowed ? { json: { task_id: operation ? "preview-retry" : "preview-1", revision: 1 } }
        : { status: 404, json: { message: raw } };
    }
    if (path === tablePath + "/lineage") return { json: { nodes: [{ id: "source", name: "orders.csv", kind: "source" }] } };
    if (path === "/tasks/preview-1") return { json: { status: "failed", error: { code: "tool_error", message: raw } } };
    if (path === "/tasks/preview-retry") return unavailable
      ? { status: 503, json: { message: raw } }
      : { json: { status: "succeeded", result_ref: "snapshot-1" } };
    if (path === "/artifacts/snapshot-1") return { json: { columns: ["amount"], rows: [["20"]] } };
  });
  await page.goto(origin + "/chat/ordinary-1");
  const chip = page.getByRole("button", { name: input.name, exact: true });
  await chip.waitFor();
  await page.reload();
  await page.getByRole("heading", { name: "今天想聊些什么？" }).waitFor();
  await page.goto(origin + "/chat/ordinary-1");
  await chip.click();
  const dialog = page.getByRole("dialog", { name: input.name });
  await dialog.getByText("本次使用的版本 1").waitFor();
  const alert = dialog.getByRole("alert");
  await alert.getByText("数据预览服务暂时不可用，请稍后重试。").waitFor();
  assert.doesNotMatch(await alert.innerText(), /cannot connect|Traceback|Users|task_internal|hash\.csv/);
  unavailable = false;
  await alert.getByRole("button", { name: "重试", exact: true }).click();
  await dialog.getByRole("cell", { name: "20" }).waitFor();
  assert.equal(attempts.length, 3);
  assert.deepEqual(attempts, [undefined, "history-preview-recovery-v1", "history-preview-recovery-v1"]);
  await dialog.getByText("本次使用的版本 1").waitFor();
  await dialog.getByRole("button", { name: "查看来源" }).click();
  await dialog.getByRole("listitem").getByText(input.name).waitFor();
  await dialog.press("Escape");
  await chip.click();
  await dialog.getByRole("cell", { name: "20" }).waitFor();
  assert.deepEqual(attempts.slice(-2), [undefined, "history-preview-recovery-v1"]);
  await dialog.press("Escape");
  allowed = false;
  await chip.click();
  await alert.getByText("当前无权读取此表，或该版本已不可用。").waitFor();
  assert.doesNotMatch(await alert.innerText(), /Traceback|Users|task_internal/);
  assert.equal(await dialog.getByRole("cell").count(), 0);
});


test("project preview hides worker internals and retries only the selected version", async t => {
  const source = { id: "source-1", name: "orders.csv", path: "/data/orders.csv", available: true, revision: 4 };
  const raw = String.raw`cannot connect C:\Users\qa\hash.csv: local data process exited (1) Traceback task_internal`;
  const requests = [];
  let revision = 4;
  let status = "failed";
  let timeout = false;
  const page = await fixture(t, ({ path, request }) => {
    if (path === "/projects/project-1") return { json: project };
    if (path === "/projects/project-1/sources") return { json: { items: [source] } };
    if (path === "/projects/project-1/sources/source-1/preview") {
      requests.push(request.headers()["idempotency-key"]);
      return { status: 202, json: { task_id: "preview-project", revision } };
    }
    if (path === "/tasks/preview-project") return timeout ? { status: 504, json: { message: raw } }
      : { json: { status, result_ref: "snapshot-project", error: { code: "tool_error", message: raw } } };
    if (path === "/artifacts/snapshot-project") return { json: { columns: ["amount"], rows: [["35"]] } };
  });
  await page.goto(origin + "/projects/project-1");
  const open = page.getByRole("button", { name: "预览数据表", exact: true });
  await open.click();
  const preview = page.getByRole("region", { name: "orders.csv · 数据预览" });
  const alert = preview.getByRole("alert");
  await alert.getByText("数据预览服务暂时不可用，请稍后重试。").waitFor();
  assert.doesNotMatch(await alert.innerText(), /cannot connect|Traceback|Users|task_internal|hash\.csv/);
  status = "succeeded";
  await alert.getByRole("button", { name: "重试", exact: true }).click();
  await preview.getByRole("cell", { name: "35" }).waitFor();
  assert.ok(requests[0] && requests[1] && requests[0] !== requests[1]);

  timeout = true;
  await open.click();
  await alert.getByText("读取超时，请稍后重试。").waitFor();
  revision = 5;
  await alert.getByRole("button", { name: "重试", exact: true }).click();
  await alert.getByText("此表已换版，请刷新项目数据后重新选择。").waitFor();
  assert.equal(requests[2], requests[3]);
  assert.equal(await preview.getByRole("cell").count(), 0);
});

test("project picker adds several sources, removes a chip and enforces the combined table limit", async t => {
  const list = Array.from({ length: 13 }, (_, index) =>
    ({ id: "s" + index, name: "sheet-" + index + ".csv", path: "/data/" + index, available: true }));
  const bodies = [];
  const page = await fixture(t, ({ path, request }) => {
    if (path === "/conversations/ordinary-1") return { json: { ...ordinary, project_id: project.id } };
    if (path === "/projects/project-1/sources") return { json: { items: list } };
    if (path === "/dialogue/skills") return { json: { items: [
      { id: "table_analysis", label: "表格分析", mode: "analysis", enabled: true },
      { id: "data_transform", label: "数据整理", mode: "transform", enabled: true },
    ] } };
    if (path === "/conversations/ordinary-1/data-workflows" && request.method() === "POST") {
      bodies.push(request.postDataJSON());
      return { status: 202, json: { id: "f2" } };
    }
  });
  await page.goto(origin + "/chat/ordinary-1");
  await page.getByText(loaded.text).waitFor();
  await page.getByRole("button", { name: "添加附件" }).click();
  await page.getByRole("button", { name: "选择项目数据表" }).click();
  const picker = page.getByRole("dialog", { name: "选择项目数据表" });
  for (const item of list.slice(0, 12)) await picker.getByRole("checkbox", { name: item.name, exact: true }).check();
  assert.ok(await picker.getByRole("checkbox", { name: list[12].name }).isDisabled());
  await picker.getByRole("button", { name: "添加所选数据表" }).click();
  for (const item of list.slice(2, 12)) await page.getByRole("button", { name: "移除 " + item.name, exact: true }).click();
  await page.getByRole("textbox", { name: "消息" }).fill("关联选中的两张表");
  const ack = page.waitForResponse(response => response.url().endsWith("/data-workflows"));
  await page.getByRole("button", { name: "发送" }).click();
  assert.equal((await ack).status(), 202);
  assert.deepEqual(bodies[0].source_ids, ["s0", "s1"]);
});


test("single-table preview explains the limit before choosing local or project tables", async t => {
  const sources = ["orders.csv", "customers.csv"].map((name, i) => ({ name, path: "/demo/" + name, id: "s" + i, available: true }));
  const uploads = [];
  const page = await fixture(t, ({ path, request }) => {
    if (path === "/dialogue/skills") return { json: { max_table_inputs: 1, items: [
      { id: "table_analysis", label: "表格分析", mode: "analysis", enabled: true },
      { id: "data_transform", label: "数据整理", mode: "transform", enabled: true },
    ] } };
    if (path === "/conversations/ordinary-1") return { json: { ...ordinary, project_id: project.id } };
    if (path === "/projects/project-1/sources") return { json: { items: sources } };
    if (request.method() === "POST") uploads.push(path);
  });
  await page.goto(origin + "/chat/ordinary-1");
  await page.getByText(loaded.text).waitFor();
  const plus = page.getByRole("button", { name: "添加附件" });
  await plus.click();
  await page.getByText(/本机单表预览每次处理一张表/).waitFor();
  const menu = page.getByRole("dialog", { name: "添加附件" });
  const choosing = page.waitForEvent("filechooser");
  await menu.getByRole("button", { name: "选择本机数据表" }).click();
  const chooser = await choosing;
  assert.equal(chooser.isMultiple(), false);
  await chooser.setFiles({ name: "local.csv", mimeType: "text/csv", buffer: Buffer.from("amount\n7\n") });
  await plus.click();
  await menu.getByRole("button", { name: "选择项目数据表" }).click();
  const picker = page.getByRole("dialog", { name: "选择项目数据表" });
  await picker.getByRole("checkbox", { name: "orders.csv" }).waitFor();
  assert.ok(await picker.getByRole("checkbox", { name: "orders.csv" }).isDisabled());
  await picker.press("Escape");
  await page.getByRole("button", { name: "移除 local.csv" }).click();
  await plus.click();
  await menu.getByRole("button", { name: "选择项目数据表" }).click();
  await picker.getByRole("checkbox", { name: "orders.csv" }).check();
  assert.ok(await picker.getByRole("checkbox", { name: "customers.csv" }).isDisabled());
  await picker.getByRole("button", { name: "添加所选数据表" }).click();
  await page.locator('input[aria-label="选择本机数据表"]').setInputFiles({ name: "another.csv", mimeType: "text/csv", buffer: Buffer.from("n\n1\n") });
  await page.getByRole("alert").getByText(/请先移除已选表/).waitFor();
  await dropOnComposer(page, [["photo.PNG", "fixture"]]);
  await page.getByRole("alert").getByText("当前无法添加图片。").waitFor();
  await dropOnComposer(page, [["another.csv", "n\n1\n"]]);
  await page.getByRole("alert").getByText(/请先移除已选表/).waitFor();
  assert.equal(await page.getByRole("button", { name: "移除 another.csv" }).count(), 0);
  assert.deepEqual(uploads.filter(path => /attachments|data-workflows|messages/.test(path)), []);
});
test("task settings bind approvals and unknown reconciliation to the displayed request", async t => {
  const path = "/tasks/approval-task";
  let phase = "approve";
  let sent = 0;
  const page = await fixture(t, ({ path: target, request, url }) => {
    if (target === "/conversations/ordinary-1/messages" && !url.searchParams.has("after"))
      return { json: { items: [{ ...loaded, task_id: "approval-task" }], after: "cursor-1" } };
    if (target === path) return { json: { goal: "合成任务", status: phase === "finished" ? "succeeded" : "waiting",
      wait_condition: phase === "approve" || phase === "reject" ? "approval" : "reconciliation",
      version: 2, cancel_requested: false,
      pending_approvals: phase === "approve" || phase === "reject" ? [{
        action_id: phase, tool:"feishu.send_message", request_hash: "request-" + phase
      }] : [],
      unsettled_actions: phase.startsWith("reconcile") ? [{
        action_id:"receipt", tool:"feishu.send_message", needs_manual_confirmation:true, reconciliation_ref: phase
      }] : [] } };
    if (target.startsWith(path + "/approvals/")) {
      assert.deepEqual(request.postDataJSON(), { decision: phase, request_hash: "request-" + phase });
      phase = phase === "approve" ? "reject" : "reconcile-old";
      return { json: {} };
    }
    if (target === path + "/actions/receipt/resolve") {
      assert.deepEqual(request.postDataJSON(), { outcome: "happened", reconciliation_ref: phase });
      if (phase === "reconcile-old") {
        phase = "reconcile-fresh";
        return { status: 409, json: { message: "stale request" } };
      }
      phase = "finished";
      sent++;
      return { json: { status: "succeeded" } };
    }
  });
  await page.goto(origin + "/chat/ordinary-1");
  await page.getByRole("button", { name: "任务详情" }).click();
  const dialog = page.getByRole("dialog", { name: "任务详情" });
  for (const label of ["允许", "拒绝", "确认已发生", "确认已发生"]) {
    page.once("dialog", confirmation => confirmation.accept());
    await dialog.getByRole("button", { name: label, exact: true }).click();
    if (label === "允许") await dialog.getByText(/已记录允许/).waitFor();
    if (label === "拒绝") await dialog.getByText("已记录拒绝。").waitFor();
    if (phase === "reconcile-fresh") await dialog.getByRole("alert").getByText(/任务状态已变化/).waitFor();
  }
  await dialog.getByText("已登记核对结果。").waitFor();
  assert.equal(sent, 1);
});

test("a pasted screenshot stays local until send and can be sent without a caption", async t => {
  const uploads = [];
  const page = await fixture(t, ({ path, url, request }) => {
    if (path === "/dialogue/skills") return { json: { items: [
      { id: "image_read", label: "图片解读", mode: "text", enabled: true },
    ] } };
    if (path === "/conversations/dara-1/attachments") {
      uploads.push(url.searchParams.get("filename"));
      return { status: 201, json: { id: "photo" } };
    }
    if (path === "/conversations/dara-1/messages" && request.method() === "POST")
      return { status: 202, json: { message_id: "m" } };
  });
  await page.goto(origin + "/chat/dara");
  const composer = page.getByRole("textbox", { name: "消息" });
  await page.locator('[aria-label="选择本机图片"]').waitFor({ state: "attached" });
  const paste = withImage => composer.evaluate((el, image) => {
    const data = new DataTransfer();
    data.setData("text/plain", "hello");
    if (image) data.items.add(new File([Uint8Array.from(atob(
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aOQAAAABJRU5ErkJggg=="
    ), ch => ch.charCodeAt(0))], "", { type: "image/png" }));
    return el.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
  }, withImage);
  assert.equal(await paste(false), true);
  assert.equal(await paste(true), false);
  const preview = page.getByRole("img", { name: "待发送图片预览" }).and(page.locator('img[src^="blob:"]'));
  await preview.waitFor();
  assert.equal(await preview.evaluate(async image => { await image.decode(); return image.naturalWidth; }), 1);
  await page.getByRole("button", { name: "移除 截图.png" }).click();
  await preview.waitFor({ state: "detached" });
  assert.equal(uploads.length, 0);
  await paste(true);
  const sent = page.waitForRequest(r => r.url().includes("dara-1/messages") && r.method() === "POST");
  await page.getByRole("button", { name: "发送", exact: true }).click();
  const body = (await sent).postDataJSON();
  assert.deepEqual(uploads, ["截图.png"]);
  assert.deepEqual(body.attachment_ids, ["photo"]);
  assert.deepEqual(body.skills, ["image_read"]);
  assert.ok(body.text);
});
