import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5196";
const evidence = process.env.DARA_DEVICE_EVIDENCE;
const project = { id: "project_a", name: "合成项目", pinned: false };
const peerProject = { id: "project_peer", name: "另一个项目", pinned: false };
const source = { id: "source_orders", path: "dataset-version:event_17", name: "合成订单.csv", revision: 17, available: true };
const dara = { id: "dara_1", title: "Dara", kind: "dara", pinned: false };
const time = "2031-01-05T03:00:00Z";
const expiry = "2031-01-12T03:15:00Z";
const device = { id: "device_lab", name: "合成设备", project_id: project.id, generation: 1, status: "active", expires_at: expiry };
const expiredDevice = { ...device, id: "device_old", name: "旧合成设备", status: "expired" };
const expiredBinding = { id: "workspace_old", directory_id: "dir_old", alias: "过期合成目录", device_id: expiredDevice.id,
  project_id: project.id, generation: 1, status: "expired", expires_at: expiry };
const managed = { items: [], workspace_management: 1, table_sync: 1 };
const bases = ["/me/devices", "/projects/" + project.id + "/workspaces", "/projects/" + project.id + "/table-syncs"];
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(async () => { await browser?.close(); });

async function browserFixture(t, handle, viewport = { width: 1010, height: 860 }) {
  const context = await browser.newContext({ viewport });
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(7000);
  page.on("dialog", dialog => { void dialog.accept(); });
  await page.clock.install({ time: new Date(time) });
  await page.addInitScript(() => {
    if (!sessionStorage.getItem("dara-device-fixture-started")) {
      sessionStorage.setItem("dara-device-fixture-started", "1");
      sessionStorage.setItem("daraos-harness-session", "device-fixture-owner");
    }
  });
  await page.route("**/api/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace(/^\/api\/harness(?=\/)/, "");
    const authorization = request.headers().authorization;
    const owner = authorization === "Bearer device-fixture-owner";
    const peer = authorization === "Bearer device-fixture-peer";
    if (path.startsWith("/device/v1/")) throw new Error("网页不能请求设备凭据路由");
    if (path === "/auth/feishu/session") return route.fulfill({ json: { enabled: false, remembered: false } });
    if (!owner && !peer) return route.fulfill({ status: 401, json: { message: "仅合成账号" } });
    const result = await handle({ path, request, owner, peer });
    const views = {
      "/me/session": { account_id: owner ? "device-owner" : "device-peer", login_method: "bearer" },
      "/me": { nickname: owner ? "设备验收甲" : "设备验收乙", use_memory: true },
      "/conversations": { items: [] },
      "/conversations/dara": dara,
      "/conversations/dara_1/messages": { items: [] },
      "/projects": { items: [owner ? project : peerProject] },
      ["/projects/" + project.id]: project,
      ["/projects/" + project.id + "/sources"]: { items: [source] },
      ["/projects/" + peerProject.id]: peerProject,
      ["/projects/" + peerProject.id + "/sources"]: { items: [] },
      "/suggestions": [],
    };
    return route.fulfill(result ?? (path in views ? { json: views[path] } : { status: 404, json: { message: "合成路由不存在" } }));
  });
  return page;
}

const button = (page, name) => page.getByRole("button", { name, exact: true });
async function capture(page, name) {
  if (evidence) await page.screenshot({ path: join(evidence, name + ".png") });
}

test("project device pairing, generation confirmation, sync conflicts and revocations", async t => {
  let paired = false;
  let binding;
  let sync;
  let directoryReadError = false;
  let deviceRevoked = false;
  const observed = [];
  const page = await browserFixture(t, ({ path, request }) => {
    const method = request.method();
    observed.push([method, path]);
    if (path === "/dialogue/skills") return { json: managed };
    if (path === bases[0]) return { json: { items: [...(paired ? [{ ...device, status: deviceRevoked ? "revoked" : "active" }] : []), expiredDevice] } };
    if (path === bases[1]) return directoryReadError
      ? { status: 404, json: { message: "cannot find this workspace" } }
      : { json: { items: [...(binding ? [binding] : []), expiredBinding] } };
    if (path === bases[2]) return { json: { items: sync ? [sync] : [] } };
    if (method === "POST" && path === bases[0] + "/pairings") {
      assert.deepEqual(request.postDataJSON(), { project_id: project.id, device_name: "合成设备" });
      return { status: 201, json: { pairing_id: "pair_fixture", code: "one-time-fixture-code", expires_at: "2031-01-05T03:01:00Z" } };
    }
    if (method === "POST" && path === bases[1] + "/workspace_lab/confirm") {
      assert.deepEqual(request.postDataJSON(), { expected_generation: 4 });
      binding = { ...binding, generation: 5, status: "active" };
      return { json: binding };
    }
    if (method === "DELETE" && path === bases[2] + "/sync_orders") {
      sync = { ...sync, status: "revoked" };
      return { json: { ...sync, current_revision: null } };
    }
    if (method === "DELETE" && path === bases[1] + "/workspace_lab") {
      binding = { ...binding, generation: 6, status: "revoked" };
      return { json: binding };
    }
    if (method === "DELETE" && path === bases[0] + "/device_lab") {
      deviceRevoked = true;
      binding = { ...binding, generation: 7, status: "revoked" };
      return { json: { ...device, generation: 2, status: "revoked" } };
    }
  });
  await page.goto(origin + "/projects/" + project.id);
  const expansion = page.getByText("设备与目录授权 · 单表同步", { exact: true });
  await expansion.waitFor();
  const management = page.getByRole("region", { name: "设备与目录授权" });
  assert.equal(await management.count(), 0);
  await expansion.click();
  const projectDevices = management.getByRole("region", { name: "项目设备" });
  const directories = management.getByRole("region", { name: "项目目录" });
  const tableSync = page.getByRole("region", { name: "单表同步" });
  await projectDevices.getByText(/旧合成设备/).waitFor();
  await directories.getByText(/过期合成目录/).waitFor();
  await directories.getByText(/已过期/).waitFor();
  await tableSync.getByText("此项目还没有单表同步绑定。").waitFor();
  await management.getByRole("textbox", { name: "设备名称" }).fill("合成设备");
  await button(management, "申请配对").click();
  const code = management.getByRole("status", { name: "本次设备配对码" });
  await code.getByText("one-time-fixture-code").waitFor();
  assert.ok(!(await page.evaluate(() => JSON.stringify(sessionStorage))).includes("one-time-fixture-code"));
  assert.ok(!(await page.evaluate(() => JSON.stringify(localStorage))).includes("one-time-fixture-code"));
  await page.clock.fastForward("01:01");
  await code.waitFor({ state: "hidden" });

  paired = true;
  binding = { id: "workspace_lab", directory_id: "dir_lab", alias: "合成资料", device_id: device.id,
    project_id: project.id, generation: 4, status: "pending", expires_at: expiry };
  await button(management, "刷新列表").click();
  await directories.getByText(/待确认/).waitFor();
  await projectDevices.getByText("设备在线状态未知").waitFor();
  await button(directories, "确认目录授权").click();
  await directories.getByText(/授权有效/).waitFor();
  await directories.getByText("workspace_lab", { exact: true }).waitFor();

  directoryReadError = true;
  await button(management, "刷新列表").click();
  await directories.getByRole("alert").getByText(/保留上次读取的记录/).waitFor();
  assert.ok(await directories.getByText("合成资料", { exact: true }).isVisible());
  assert.ok(await button(directories, "撤销目录授权").isDisabled());
  directoryReadError = false;
  sync = { id: "sync_orders", source_id: source.id, workspace_binding_id: binding.id, format: "csv",
    status: "conflict", revision: 16, current_revision: 17, synced_at: time, expires_at: expiry };
  await button(management, "刷新列表").click();
  await tableSync.getByText(/版本冲突/).waitFor();
  await tableSync.getByText("最近同步版本：16").waitFor();
  await tableSync.getByText("项目当前版本：17").waitFor();
  await tableSync.getByText(/版本冲突/).scrollIntoViewIfNeeded();
  await capture(page, "B-project-conflict");
  await button(tableSync, "撤销同步授权").click();
  await tableSync.getByText(/已撤销/).waitFor();
  await tableSync.getByText("项目当前版本：17").waitFor();

  await button(directories, "撤销目录授权").click();
  await directories.getByText(/已撤销/).waitFor();
  await button(projectDevices, "撤销设备授权").click();
  await projectDevices.getByText(/已撤销/).waitFor();
  assert.ok(observed.some(([method, path]) => method === "DELETE" && path === bases[0] + "/device_lab"));
});

test("account settings show empty and error separately and switch identity without retaining earlier devices", async t => {
  let forbidden = false;
  let revoked = false;
  const page = await browserFixture(t, ({ path, owner, request }) => {
    if (path === "/dialogue/skills") return { json: managed };
    if (path === "/me/browser-session") return { json: { available: false, remembered: false } };
    if (path === bases[0]) {
      if (!owner) return { json: { items: [] } };
      if (forbidden) return { status: 403, json: { message: "fixture unavailable" } };
      return { json: { items: [{ ...device, status: revoked ? "revoked" : "active" }] } };
    }
    if (path === bases[0] + "/" + device.id && request.method() === "DELETE") {
      revoked = true;
      return { json: { ...device, status: "revoked" } };
    }
  }, { width: 390, height: 844 });
  await page.goto(origin + "/settings");
  const settings = page.getByRole("dialog", { name: "设置" });
  await button(settings, "设备").click();
  const list = settings.getByRole("region", { name: "已配对设备" });
  await list.getByText("合成设备", { exact: true }).waitFor();
  await list.getByText(/所属项目：合成项目/).waitFor();

  forbidden = true;
  await button(list, "刷新列表").click();
  await list.getByRole("alert").waitFor();
  assert.ok(await list.getByText("合成设备", { exact: true }).isVisible());
  assert.ok(await button(list, "撤销设备授权").isDisabled());
  forbidden = false;
  await button(list, "刷新列表").click();
  await button(list, "撤销设备授权").click();
  await list.getByText(/已撤销/).waitFor();
  await capture(page, "B-account-mobile");

  await button(settings, "个人信息").click();
  await button(settings, "切换账号").click();
  const login = page.getByLabel("Harness 访问令牌");
  await login.fill("device-fixture-peer");
  await button(page, "连接").click();
  await button(page, "打开侧栏").click();
  await page.getByRole("button", { name: "设备验收乙的个人设置" }).click();
  await button(settings, "设备").click();
  await list.getByText("此账号还没有已配对设备。").waitFor();
  assert.equal(await list.getByText("合成设备", { exact: true }).count(), 0);
});

test("unknown or absent device capabilities retain project data without calling device management", async t => {
  const calls = [];
  const page = await browserFixture(t, ({ path }) => {
    if (path === "/dialogue/skills") return { json: { items: [], workspace_management: 2 } };
    if (bases.some(base => path.startsWith(base))) calls.push(path);
  });
  await page.goto(origin + "/projects/" + project.id);
  await page.getByRole("heading", { name: "合成订单.csv" }).waitFor();
  assert.deepEqual(calls, []);
  assert.equal(await page.getByRole("region", { name: "设备与目录授权" }).count(), 0);
  assert.equal(await page.getByRole("region", { name: "单表同步" }).count(), 0);
});
