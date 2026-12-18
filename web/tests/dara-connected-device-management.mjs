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

test("project popover follows the trigger, checks folder access and saves the project name", async t => {
  let canReveal = true;
  let revealed = 0;
  let renamed;
  const page = await browserFixture(t, ({path, request}) => {
    if (path === "/dialogue/skills") return { json: { ...managed, local_session: 1, local_folder_tree: 1, local_device_bridge: 1, project_rename: 1 } };
    if (path.startsWith("/me/local-session")) return { json: { status: "connected", auto_connect: true, verified_at: time } };
    if (path === bases[1]) return { json: { items: [{ ...expiredBinding, alias: "秋季订单", status: "active" }] } };
    if (path === "/projects/project_a/local-folder") return { json: { status: "available", alias: "秋季订单", can_reveal: canReveal } };
    if (path === "/projects/project_a/local-folder/reveal") { revealed++; return { json: { opened: true } }; }
    if (path === "/projects/project_a" && request.method() === "PATCH") {
      renamed = request.postDataJSON();
      return { json: { ...project, ...renamed } };
    }
  });
  await page.goto(origin + "/");
  const trigger = button(page, "合成项目 项目操作");
  const menu = page.getByRole("menu", {name: "合成项目 项目操作"});
  const item = name => menu.getByRole("menuitem", {name, exact: true});
  await trigger.click();
  await item("打开本机文件夹").waitFor();
  const anchor = await trigger.boundingBox(), pop = await menu.boundingBox();
  assert.ok(Math.abs(pop.x - anchor.x - anchor.width) < 10 && Math.abs(pop.y - anchor.y) < 10);
  await capture(page, "menu-light");
  await item("打开本机文件夹").click();
  await menu.waitFor({ state: "hidden" });
  canReveal = false;
  await button(page, "切换深色").click();
  await trigger.click();
  await item("置顶").focus();
  await page.keyboard.press("ArrowDown");
  assert.ok(await item("项目设置").evaluate(node => document.activeElement === node));
  assert.equal(await item("打开本机文件夹").count(), 0);
  await item("项目设置").click();
  const settings = page.getByRole("dialog", {name: "项目设置"});
  await settings.getByText("秋季订单").waitFor();
  await settings.getByLabel("项目名称").fill("订单分析");
  await capture(page, "settings-dark");
  await button(settings, "保存").click();
  await button(page, "订单分析 项目操作").waitFor();
  assert.deepEqual(renamed, {name: "订单分析"});
  assert.equal(revealed, 1);
});

test("project popover supports Escape, pin and cancelled removal on older deployments", async t => {
  let pinned = false, deleted = false;
  const page = await browserFixture(t, ({path, request}) => {
    if (path === "/dialogue/skills") return { json: { items: [] } };
    if (path === "/projects") return { json: { items: deleted ? [] : [{ ...project, pinned }] } };
    if (path === "/projects/project_a/pin" && request.method() === "PUT") {
      pinned = request.postDataJSON().pinned;
      return { json: { ...project, pinned } };
    }
    if (path === "/projects/project_a" && request.method() === "DELETE") {
      deleted = true;
      return { json: {} };
    }
  }, {width: 375, height: 740});
  await page.goto(origin + "/");
  await button(page, "打开侧栏").click();
  const trigger = button(page, "合成项目 项目操作");
  const menu = page.getByRole("menu", {name: "合成项目 项目操作"});
  const item = name => menu.getByRole("menuitem", {name, exact: true});
  await trigger.click();
  await item("置顶").waitFor();
  assert.ok(await menu.evaluate(node => {
    const box = node.getBoundingClientRect();
    return box.left >= 0 && box.right <= innerWidth && box.bottom <= innerHeight;
  }));
  await capture(page, "menu-narrow");
  await page.keyboard.press("Escape");
  await menu.waitFor({state: "hidden"});
  assert.ok(await trigger.evaluate(node => document.activeElement === node));
  await trigger.click();
  await item("置顶").click();
  await button(page, "合成项目 · 置顶").waitFor();
  await trigger.click();
  await item("取消置顶").waitFor();
  await item("项目设置").click();
  const settings = page.getByRole("dialog", {name: "项目设置"});
  assert.equal(await settings.getByLabel("项目名称").isEditable(), false);
  assert.equal(await button(settings, "保存").count(), 0);
  await button(settings, "关闭").click();
  page.removeAllListeners("dialog");
  page.once("dialog", prompt => prompt.dismiss());
  await trigger.click();
  await item("移除项目").click();
  await trigger.click();
  assert.equal(deleted, false);
  page.once("dialog", prompt => prompt.accept());
  await item("移除项目").click();
  await trigger.waitFor({state: "hidden"});
  assert.ok(deleted);
});

test("web device settings go straight to the selected project authorization on a narrow screen", async t => {
  const page = await browserFixture(t, ({path}) => {
    if (path === "/dialogue/skills") return { json: managed };
    if (bases.includes(path)) return { json: { items: [] } };
  }, {width: 390, height: 810});
  await page.goto(origin + "/settings");
  const settings = page.getByRole("dialog", {name: "设置"});
  await button(settings, "设备").click();
  await button(settings, "管理项目授权").waitFor();
  await capture(page, "devices-narrow");
  await button(settings, "管理项目授权").click();
  const data = page.getByRole("dialog", {name: "合成项目 · 项目数据"});
  await button(data, "申请配对").waitFor();
  assert.ok(await data.evaluate(node => node.scrollWidth <= node.clientWidth));
  await capture(page, "access-narrow");
});

test("project data and device access align and support keyboard navigation at 717px", async t => {
  const candidate = { ...source, id: "extra", name: "可添加流水表.csv", path: "fixture/uploads/ledger.csv" };
  const recorded = [];
  const transfers = [];
  const uploadedSource = { ...source, path: "private-uploads/test/orders.csv" };
  const root = "/projects/" + project.id;
  const binding = { ...expiredBinding, alias: "零售资料", device_id: device.id, status: "active" };
  const sync = { id: "sync_orders", source_id: source.id, workspace_binding_id: binding.id, format: "csv",
    status: "conflict", revision: 16, current_revision: 17, synced_at: time, expires_at: expiry };
  const page = await browserFixture(t, ({path, request}) => {
    if (path === "/dialogue/skills") return { json: { ...managed, foreground_tables: { uploads: 1, versions: 1 } } };
    if (path === "/foreground" + root + "/uploads") {
      transfers.push([request.method(), new URL(request.url()).searchParams.get("filename")]);
      return { status: 201, json: {} };
    }
    if (path === "/foreground" + root + "/sources/" + source.id + "/versions") {
      transfers.push([request.method(), request.headers()["expected-revision"]]);
      return { json: { outcome: "created", revision: 18 } };
    }
    if (path === root + "/sources" && request.method() === "GET") return { json: { items: [uploadedSource] } };
    if (path === root + "/available-sources") {
      recorded.push(new URL(request.url()).searchParams.get("q"));
      return { json: { items: [candidate] } };
    }
    if (path === root + "/sources" && request.method() === "POST") {
      recorded.push(request.postDataJSON());
      return { json: candidate };
    }
    if (path === bases[0]) return { json: { items: [device] } };
    if (path === bases[1]) return { json: { items: [binding] } };
    if (path === bases[2]) return { json: { items: [sync] } };
  }, { width: 717, height: 889 });
  await page.goto(origin + root);
  const dialog = page.getByRole("dialog", { name: "合成项目 · 项目数据" });
  const toolbar = dialog.getByRole("region", { name: "项目数据工具" });
  const upload = toolbar.locator("label.dara-project-upload");
  const refresh = button(toolbar, "刷新项目数据");
  const search = toolbar.getByRole("textbox", { name: "查找已授权的数据源" });
  const find = button(toolbar, "查找数据源");
  await dialog.getByRole("article", { name: source.name }).waitFor();
  const syncRegion = dialog.getByRole("region", { name: "单表同步" });
  assert.equal(await syncRegion.count(), 0);
  const alignment = element => element.boundingBox().then(({ y, height }) => [y, height]);
  assert.deepEqual(await alignment(search), await alignment(find));
  assert.deepEqual(await alignment(upload), await alignment(refresh));
  await capture(page, "项目数据-浅色-717");
  await search.fill("流水");
  await search.press("Enter");
  await button(toolbar, "添加 " + candidate.name).click();
  await button(toolbar, "添加 " + candidate.name).waitFor({ state: "hidden" });
  assert.deepEqual(recorded, ["流水", { path: candidate.path }]);
  const file = { name: "合成.csv", mimeType: "text/csv", buffer: Buffer.from("quantity\n7\n") };
  await toolbar.getByLabel("上传数据表", { exact: true }).setInputFiles(file);
  await dialog.getByRole("status").getByText("上传成功。").waitFor();
  const card = dialog.getByRole("article", { name: source.name });
  await card.getByText("更多操作", { exact: true }).press("Enter");
  await card.getByLabel("上传新版本", { exact: true }).setInputFiles(file);
  await dialog.getByRole("status").getByText(/已发布新版本.*18/).waitFor();
  assert.deepEqual(transfers, [["POST", file.name], ["PUT", "17"]]);
  await card.getByText("更多操作", { exact: true }).press("Enter");
  const devices = button(dialog, "设备与同步");
  await devices.press("Enter");
  const management = dialog.getByRole("region", { name: "设备与目录授权" });
  await management.getByText("零售资料", { exact: true }).waitFor();
  await syncRegion.getByText(/版本冲突/).waitFor();
  assert.equal(await toolbar.isVisible(), false);
  assert.ok(await dialog.evaluate(node => node.scrollWidth <= node.clientWidth));
  await capture(page, "项目授权同步-浅色-717");
  await button(dialog, "数据表").press("Space");
  assert.equal(await search.inputValue(), "流水");
  assert.equal(await syncRegion.isVisible(), false);

  await page.addInitScript(() => localStorage.setItem("daraos-harness-theme:device-owner", "dark"));
  await page.goto(origin);
  await page.goto(origin + root);
  await dialog.getByRole("article", { name: source.name }).waitFor();
  assert.equal(await page.locator(".dara-workspace").getAttribute("data-theme"), "dark");
  await capture(page, "项目数据-深色-717");
  await devices.click();
  await syncRegion.getByText(/版本冲突/).waitFor();
  await capture(page, "项目授权同步-深色-717");
});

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
  const expansion = button(page, "设备与同步");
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
  await button(tableSync, "刷新列表").click();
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

test("the local browser bridge connects only after an explicit folder pick and still requires directory confirmation", async t => {
  const localPath = "/projects/" + project.id + "/local-device";
  let local = null;
  let prior = null;
  let binding = null;
  const pickerRequests = [];
  let releasePicker;
  const pickerGate = new Promise(resolve => { releasePicker = resolve; });
  t.after(() => releasePicker());
  let localReads = 0;
  let directoryReads = 0;
  let connections = 0;
  const requests = [];
  const page = await browserFixture(t, async ({ path, request }) => {
    requests.push(path);
    if (path === "/dialogue/skills") return { json: { ...managed, local_device_bridge: 1 } };
    if (path === localPath) { localReads++; return { json: { device: local } }; }
    if (path === localPath + "/directory") {
      assert.equal(request.method(), "POST");
      pickerRequests.push(request.postDataJSON());
      if (pickerRequests.length === 1 || pickerRequests.length === 3) return { json: { binding: null } };
      await pickerGate;
      connections++;
      local = { ...device, id: "device_local_" + connections, name: "合成本机" };
      binding = { id: "workspace_selected", directory_id: "dir_selected", alias: "研究资料", device_id: local.id,
        project_id: project.id, generation: 4, status: "pending", expires_at: expiry };
      return { json: { binding } };
    }
    if (path === bases[0]) return { json: { items: [local, prior].filter(Boolean) } };
    if (path === bases[1]) { directoryReads++; return { json: { items: binding ? [binding] : [] } }; }
    if (path === bases[1] + "/workspace_selected/confirm") {
      assert.deepEqual(request.postDataJSON(), { expected_generation: 4 });
      binding = { ...binding, status: "active", generation: 5 };
      return { json: binding };
    }
    if (path === bases[0] + "/device_local_1" && request.method() === "DELETE") {
      prior = { ...local, status: "revoked" };
      local = null;
      binding = { ...binding, status: "revoked" };
      return { json: prior };
    }
    if (path === bases[2]) return { json: { items: [] } };
  }, { width: 390, height: 844 });
  await page.addInitScript(() => {
    const timeout = AbortSignal.timeout.bind(AbortSignal);
    window.directoryTimeouts = [];
    AbortSignal.timeout = value => {
      window.directoryTimeouts.push(value);
      return timeout(value);
    };
  });

  await page.goto(origin + "/projects/" + project.id);
  const expansion = button(page, "设备与同步");
  await expansion.click();
  const management = page.getByRole("region", { name: "设备与目录授权" });
  const projectDevices = management.getByRole("region", { name: "项目设备" });
  const directories = management.getByRole("region", { name: "项目目录" });
  const identified = management.getByText("已识别本机 · 首次选择文件夹时自动连接", { exact: true });
  await identified.waitFor();
  assert.equal(pickerRequests.length, 0);
  assert.equal(await management.getByRole("textbox", { name: "设备名称" }).count(), 0);
  assert.equal(await button(management, "连接本机").count(), 0);
  const alias = management.getByRole("textbox", { name: "目录别名" });
  assert.equal(await alias.inputValue(), "项目资料");
  await alias.fill("研究资料");
  await management.getByText(/Windows 文件夹选择框/).waitFor();
  await button(management, "选择文件夹").click();
  await management.getByText("未选择文件夹。").waitFor();
  await directories.getByText("此项目还没有目录授权。").waitFor();
  await projectDevices.getByText("此项目还没有已配对设备。").waitFor();
  await identified.waitFor();
  assert.equal(connections, 0);

  await button(management, "选择文件夹").click();
  await page.waitForFunction(() => window.directoryTimeouts.filter(value => value > 90000).length === 2);
  assert.ok(await button(management, "选择文件夹").isDisabled());
  const beforeRefresh = directoryReads;
  releasePicker();
  await management.getByText("已选择文件夹，请在项目目录中确认授权。").waitFor();
  await management.getByText(/已连接本机 · 合成本机/).waitFor();
  await projectDevices.getByText("合成本机", { exact: true }).waitFor();
  assert.equal(await projectDevices.getByText("设备在线状态未知").count(), 0);
  const confirmation = button(directories, "确认目录授权");
  await confirmation.waitFor();
  assert.match(await confirmation.getAttribute("class"), /dara-primary/);
  assert.ok(directoryReads > beforeRefresh);
  await capture(page, "本机目录待确认-390");
  await confirmation.click();
  await directories.getByText(/授权有效/).waitFor();

  const beforeReopen = localReads;
  await page.goto(origin + "/projects/" + project.id);
  await expansion.click();
  await management.getByText(/已连接本机 · 合成本机/).waitFor();
  await directories.getByText(/授权有效/).waitFor();
  assert.ok(localReads > beforeReopen);
  await alias.fill("研究资料");
  await button(management, "选择文件夹").click();
  await management.getByText("未选择文件夹。").waitFor();
  assert.deepEqual(pickerRequests[2], { alias: "研究资料", device_id: "device_local_1" });

  await button(projectDevices, "撤销设备授权").click();
  await directories.getByText(/已撤销/).waitFor();
  await identified.waitFor();
  await page.goto(origin + "/projects/" + project.id);
  await expansion.click();
  await identified.waitFor();
  assert.equal(connections, 1);
  assert.equal(pickerRequests.length, 3);
  await alias.fill("研究资料");
  await button(management, "选择文件夹").click();
  await management.getByText(/已连接本机 · 合成本机/).waitFor();
  await button(directories, "确认目录授权").waitFor();
  assert.equal(connections, 2);
  assert.deepEqual(pickerRequests, [
    { alias: "研究资料" }, { alias: "研究资料" },
    { alias: "研究资料", device_id: "device_local_1" }, { alias: "研究资料" },
  ]);
  assert.equal(await button(management, "申请配对").count(), 0);
  assert.ok(!requests.includes(localPath + "/pair"));
  assert.ok(!requests.includes(bases[0] + "/pairings"));

  await page.goto(origin + "/settings");
  const settings = page.getByRole("dialog", { name: "设置" });
  await button(settings, "设备").click();
  const list = settings.getByRole("region", { name: "已配对设备" });
  await list.getByText("在项目数据页选择文件夹时自动连接本机。").waitFor();
  await button(list, "撤销设备授权").waitFor();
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
    if (path === "/dialogue/skills") return { json: { items: [], workspace_management: 2, local_device_bridge: 1 } };
    if (bases.some(base => path.startsWith(base))) calls.push(path);
  });
  await page.goto(origin + "/projects/" + project.id);
  await page.getByRole("heading", { name: "合成订单.csv" }).waitFor();
  assert.deepEqual(calls, []);
  assert.equal(await page.getByRole("region", { name: "设备与目录授权" }).count(), 0);
  assert.equal(await page.getByRole("region", { name: "单表同步" }).count(), 0);
});
