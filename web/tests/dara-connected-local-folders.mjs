import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5298";
const checked = "2031-01-05T03:00:00Z";
const project = { id: "project_synthetic", name: "合成库存目录", pinned: false };
const selection = {
  selection_id: "selection_synthetic", alias: "合成目录", expires_at: "2031-01-05T03:05:00Z",
  permission: "read", access_expires_at: "2031-01-12T03:00:00Z", existing_project: null,
};
const binding = {
  id: "workspace_synthetic", alias: selection.alias, device_id: "device_synthetic", project_id: project.id,
  expires_at: selection.access_expires_at, generation: 2, status: "active", permission: "read",
};
const byButton = (view, name) => view.getByRole("button", { name, exact: true });
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
});
after(async () => { await browser?.close(); });

async function setup(t) {
  const context = await browser.newContext({ viewport: { width: 1130, height: 850 } });
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(7000);
  await page.addInitScript(() => {
    if (!sessionStorage.getItem("folder-fixture-started")) {
      sessionStorage.setItem("folder-fixture-started", "1");
      sessionStorage.setItem("daraos-harness-session", "synthetic-local-owner");
    }
  });
  const observed = [];
  const store = { status: "disconnected", auto_connect: true, online: true, selections: [], projects: [], loseResponse: false };
  const status = () => ({ status: store.status, auto_connect: store.auto_connect,
    verified_at: store.status === "connected" ? checked : null });
  await page.route("**/api/harness/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/api\/harness/, "");
    const method = request.method();
    const auth = request.headers().authorization;
    const owner = auth === "Bearer synthetic-local-owner";
    const peer = auth === "Bearer synthetic-peer";
    const json = (data, code = 200) => route.fulfill({ status: code, json: data });
    if (path === "/auth/feishu/session") return json({ enabled: false, remembered: false });
    if (path === "/me/browser-session") return json({ available: false, remembered: false, pairing: false });
    if (!owner && !peer) return json({ message: "仅合成账号" }, 401);
    if (path === "/me/session") return json({ account_id: owner ? "test-owner" : "test-peer", login_method: "bearer" });
    if (path === "/me") return json({ nickname: owner ? "合成甲" : "合成乙", use_memory: true });
    if (path === "/dialogue/skills") return json({ items: [], ...(owner ? {
      local_session: 1, local_folder_projects: 1, workspace_management: 1, local_device_bridge: 1,
    } : {}) });
    if (path.startsWith("/me/local-") || path === "/projects/open-local-folder" || path.endsWith("/local-device/directory")) {
      assert.ok(owner, "The peer never reaches an owner-only route");
      observed.push({ path, method, query: url.search, data: request.postDataJSON(), key: request.headers()["idempotency-key"] });
    }
    if (path === "/me/local-session/connect" && method === "POST") {
      const { explicit } = request.postDataJSON();
      if (explicit) store.auto_connect = true;
      if (store.auto_connect) store.status = store.online ? "connected" : "unavailable";
      return json(status());
    }
    if (path === "/me/local-session" && method === "GET") return json(status());
    if (path === "/me/local-session" && method === "DELETE") {
      if (url.search !== "?reason=logout") store.auto_connect = false;
      store.status = "disconnected";
      return json(status());
    }
    if (path === "/me/local-folder-selections" && method === "POST") {
      assert.equal(store.status, "connected");
      assert.deepEqual(request.postDataJSON(), {});
      return json({ selection: store.selections.shift() ?? null });
    }
    if (path === "/projects/open-local-folder" && method === "POST") {
      const data = request.postDataJSON();
      const key = request.headers()["idempotency-key"];
      assert.deepEqual(data, { selection_id: selection.selection_id, name: project.name, permission: "read" });
      assert.ok(key);
      store.projects = [project];
      if (store.loseResponse) {
        store.loseResponse = false;
        return route.abort("connectionreset");
      }
      return json({ project, binding });
    }
    if (path === "/projects" && method === "POST") {
      return json({ id: "empty_project", name: request.postDataJSON().name, pinned: false }, 201);
    }
    if (path === "/projects") return json({ items: owner ? store.projects : [] });
    if (path === "/projects/" + project.id && owner) return json(project);
    if (path === "/projects/" + project.id + "/local-device" && owner) return json({ device: null });
    if (path === "/projects/" + project.id + "/workspaces" && owner) return json({ items: [binding] });
    if (path === "/projects/" + project.id + "/sources" && owner) return json({ items: [] });
    if (path === "/me/devices" || path === "/conversations") return json({ items: [] });
    if (path === "/conversations/dara") return json({ id: "dara_1", title: "Dara", kind: "dara" });
    return json({ message: "无该合成接口" }, 404);
  });
  await page.goto(origin);
  const sidebar = page.getByRole("complementary", { name: "聊天侧栏" });
  await byButton(sidebar, "合成甲的个人设置").waitFor();
  return { page, sidebar, store, observed };
}

test("starts a live connection without projects, cancels selection, then recovers one folder open by key", async t => {
  const { page, sidebar, store, observed } = await setup(t);
  await byButton(sidebar, "合成甲的个人设置").click();
  const settings = page.getByRole("dialog", { name: "设置" });
  await byButton(settings, "设备").click();
  const local = settings.getByRole("region", { name: "本机连接" });
  await local.getByRole("status").filter({ hasText: "已连接" }).waitFor();
  await byButton(local, "重新核验").click();
  assert.ok(observed.some(call => call.method === "GET" && call.path === "/me/local-session"));
  assert.ok(observed.some(call => call.method === "POST" && call.path === "/me/local-session/connect" && call.data.explicit === false));
  assert.equal(store.projects.length, 0);
  assert.equal(await settings.getByText(/最近核验/).count(), 1);
  await byButton(settings, "关闭弹窗").click();

  await byButton(sidebar, "新建项目").click();
  const start = page.getByRole("dialog", { name: "添加项目" });
  await byButton(start, "新建空项目").waitFor();
  await byButton(start, "添加本地文件夹").click();
  await page.waitForFunction(() => document.querySelector("[aria-label='添加项目']") &&
    [...document.querySelectorAll("[aria-label='添加项目'] button")].some(button =>
      button.textContent === "添加本地文件夹" && !button.disabled));
  assert.equal(observed.filter(call => call.path === "/me/local-folder-selections").length, 1);
  assert.equal(observed.filter(call => call.path === "/projects/open-local-folder").length, 0);

  store.selections.push(selection);
  store.loseResponse = true;
  await byButton(start, "添加本地文件夹").click();
  const form = page.getByRole("dialog", { name: "确认本地文件夹项目" });
  await form.getByText("授权范围：所选文件夹内的资料，只读").waitFor();
  await form.getByText(/授权有效期至/).waitFor();
  const projectName = form.getByRole("textbox", { name: "项目名称" });
  assert.equal(await projectName.getAttribute("maxlength"), "100");
  await projectName.fill(project.name);
  await byButton(form, "确认创建并打开").click();
  await form.getByRole("alert").getByText(/可以重试本次确认/).waitFor();
  await byButton(form, "重试本次确认").click();
  await page.getByRole("heading", { name: project.name, level: 1, exact: true }).waitFor();
  assert.equal(await byButton(sidebar, project.name).getAttribute("aria-pressed"), "true");
  const opened = observed.filter(call => call.path === "/projects/open-local-folder");
  assert.equal(opened.length, 2);
  assert.deepEqual(opened[0], opened[1]);
  assert.equal(store.projects.length, 1);

  store.selections.push({ ...selection, existing_project: project });
  await byButton(sidebar, "新建项目").click();
  await byButton(start, "添加本地文件夹").click();
  await byButton(form, "确认打开项目").waitFor();
  assert.equal(await form.getByRole("textbox", { name: "项目名称" }).getAttribute("readonly"), "");
  await byButton(form, "确认打开项目").click();
  await form.waitFor({ state: "hidden" });
  assert.equal(store.projects.length, 1);
});

test("keeps a manual disconnect across reload, allows explicit recovery, and clears on account switch", async t => {
  const { page, sidebar, store, observed } = await setup(t);
  async function deviceSettings() {
    await byButton(sidebar, "合成甲的个人设置").click();
    const dialog = page.getByRole("dialog", { name: "设置" });
    await byButton(dialog, "设备").click();
    return dialog;
  }
  let dialog = await deviceSettings();
  let local = dialog.getByRole("region", { name: "本机连接" });
  await byButton(local, "断开本机").click();
  await local.getByRole("status").filter({ hasText: "已断开" }).waitFor();
  assert.equal(store.auto_connect, false);
  await page.reload();
  dialog = await deviceSettings();
  local = dialog.getByRole("region", { name: "本机连接" });
  await local.getByText(/已关闭自动连接/).waitFor();
  assert.equal(store.status, "disconnected");

  await page.goto(origin + "/projects/" + project.id);
  const projectData = page.getByRole("dialog", { name: project.name + " · 项目数据" });
  await projectData.getByText("设备与目录授权", { exact: true }).first().click();
  await projectData.getByText(/请在设置的设备页连接本机/).waitFor();
  assert.ok(await byButton(projectData, "选择文件夹").isDisabled());
  await byButton(projectData, "撤销目录授权").waitFor();
  assert.equal(observed.filter(call => call.path.endsWith("/local-device/directory")).length, 0);
  await byButton(projectData, "关闭弹窗").click();
  dialog = await deviceSettings();
  local = dialog.getByRole("region", { name: "本机连接" });
  await local.getByText(/已关闭自动连接/).waitFor();

  store.online = false;
  await byButton(local, "连接本机").click();
  await local.getByRole("status").filter({ hasText: "本机暂不可用" }).waitFor();
  store.online = true;
  await byButton(local, "重试连接").click();
  await local.getByRole("status").filter({ hasText: "已连接" }).waitFor();
  await byButton(dialog, "个人信息").click();
  await byButton(dialog, "切换账号").click();
  const token = page.getByLabel("Harness 访问令牌");
  await token.fill("synthetic-peer");
  await byButton(page, "连接").click();
  await byButton(sidebar, "合成乙的个人设置").waitFor();
  assert.ok(observed.some(call => call.method === "DELETE" && call.query === "?reason=logout"));
  assert.equal(store.status, "disconnected");
  await byButton(sidebar, "新建项目").click();
  await page.getByRole("dialog", { name: "新建项目", exact: true }).getByRole("textbox", { name: "项目名称" }).waitFor();
  assert.equal(await byButton(page, "添加本地文件夹").count(), 0);
});

test("keeps the chat attachment control separate from the folder picker", async t => {
  const { page, observed } = await setup(t);
  await byButton(page, "添加附件").click();
  const attachments = page.getByRole("dialog", { name: "添加附件" });
  await attachments.waitFor();
  assert.equal(await byButton(attachments, "添加本地文件夹").count(), 0);
  await page.locator(".dara-composer").evaluate(form => {
    const data = new DataTransfer();
    data.items.add(new File(["looks like a supported file"], "marked-directory.csv", { type: "text/csv" }));
    const prototype = DataTransferItem.prototype;
    const regular = prototype.webkitGetAsEntry;
    prototype.webkitGetAsEntry = function () { return { isDirectory: true }; };
    try {
      form.dispatchEvent(new DragEvent("drop", { dataTransfer: data, bubbles: true, cancelable: true }));
    } finally {
      prototype.webkitGetAsEntry = regular;
    }
  });
  await page.getByRole("alert").filter({ hasText: /聊天附件只能添加文件/ }).waitFor();
  assert.equal(observed.filter(call => call.path === "/me/local-folder-selections").length, 0);
  assert.equal(await page.getByLabel("marked-directory.csv").count(), 0);
});
