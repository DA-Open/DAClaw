import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const evidence = process.env.DARA_SETTINGS_EVIDENCE;
const routeBase = "/me/model/profiles";
const service = "https://fixture-model.example/v1";
const otherService = "https://second-model.example/v1";
const secretA = "test-only-fixture-key-A";
const secretB = "test-only-fixture-key-B";
const secretC = "test-only-fixture-key-C";
const token = "model-settings-browser-fixture";
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(async () => { await browser?.close(); });

async function context(t, viewport, handle) {
  const ctx = await browser.newContext({ viewport });
  t.after(() => ctx.close());
  const page = await ctx.newPage();
  page.setDefaultTimeout(9000);
  await page.addInitScript(value => sessionStorage.setItem("daraos-harness-session", value), token);
  await page.route("**/api/harness/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace("/api/harness", "");
    const fixtures = {
      "/auth/feishu/session": { enabled: true, remembered: false },
      "/me/session": { account_id: "settings-browser", login_method: "bearer" },
      "/me": { nickname: "验收身份", use_memory: true },
      "/conversations": { items: [] },
      "/conversations/dara": { id: "dara", title: "Dara", kind: "dara", pinned: false },
      "/projects": { items: [] },
      "/dialogue/skills": { items: [] },
    };
    const reply = handle(path, request);
    if (reply) {
      assert.equal(request.headers().authorization, "Bearer " + token);
      await route.fulfill(reply);
    } else if (fixtures[path]) await route.fulfill({ json: fixtures[path] });
    else await route.fulfill({ status: 404, json: { message: "未提供测试路由" } });
  });
  return page;
}

async function openModels(page) {
  await page.goto(origin + "/settings");
  const settings = page.getByRole("dialog", { name: "设置", exact: true });
  await settings.getByRole("button", { name: "模型", exact: true }).click();
  return settings.getByRole("region", { name: "模型", exact: true });
}

function profile(id, name, model, baseUrl = service) {
  return { id, name, model, base_url: baseUrl, api_key_mask: "••••••••" };
}

test("multiple profiles preserve independent credentials, require explicit actions, and round-trip on reload", async t => {
  let items = [];
  let activeId = null;
  let selectionRequired = false;
  let rejectActivation = true;
  const outbound = [];
  const saved = () => ({ enabled: true, items, active_id: activeId, selection_required: selectionRequired });
  const page = await context(t, { width: 904, height: 881 }, (path, request) => {
    if (path !== "/me/model/list" && !path.startsWith(routeBase)) return;
    if (path === routeBase && request.method() === "GET") return { json: saved() };
    const payload = request.postDataJSON();
    outbound.push([request.method(), path, payload]);
    if (path === routeBase && request.method() === "POST") {
      const id = items.length ? "backup" : "primary";
      items.push(profile(id, payload.name, payload.model, payload.base_url));
      if (items.length === 1) activeId = id;
      return { json: saved() };
    }
    if (path === "/me/model/list") return { json: { items: ["model-a", "model-b2"] } };
    if (path.endsWith("/activate")) {
      if (rejectActivation) {
        rejectActivation = false;
        return { status: 503, json: { message: "暂时无法启用该配置" } };
      }
      activeId = "backup";
      return { json: saved() };
    }
    if (path.endsWith("/check")) return { json: { ok: true } };
    if (path === routeBase + "/backup" && request.method() === "PATCH") {
      const { api_key: _, ...maskedChanges } = payload;
      items = items.map(row => row.id === "backup" ? { ...row, ...maskedChanges } : row);
      return { json: saved() };
    }
    if (path === routeBase + "/backup" && request.method() === "DELETE") {
      items = items.filter(row => row.id !== "backup");
      activeId = null;
      selectionRequired = true;
      return { json: saved() };
    }
    throw new Error("Unexpected model mutation " + path);
  });

  const region = await openModels(page);
  await region.getByText("还没有个人模型配置。", { exact: false }).waitFor();
  assert.deepEqual(outbound, []);
  async function newProfile(name, secret) {
    await region.getByRole("button", { name: "添加模型", exact: true }).click();
    const add = page.getByRole("dialog", { name: "添加模型配置", exact: true });
    await add.getByLabel("配置名称").fill(name);
    await add.getByLabel("模型服务 URL").fill(service);
    await add.getByLabel("API 密钥").fill(secret);
    return add;
  }

  const addA = await newProfile("工作模型", secretA);
  await addA.getByRole("button", { name: "读取可用模型" }).click();
  await addA.getByLabel("选择服务商模型").selectOption("model-a");
  await addA.getByRole("button", { name: "保存配置" }).click();
  const first = region.getByRole("article", { name: "工作模型" });
  await first.getByText("使用中", { exact: true }).waitFor();
  assert.deepEqual(outbound, [
    ["POST", "/me/model/list", { base_url: service, api_key: secretA }],
    ["POST", routeBase, { base_url: service, model: "model-a", name: "工作模型", api_key: secretA }],
  ]);

  const addB = await newProfile("备用模型", secretB);
  await addB.getByLabel("模型名称（API ID）").fill("model-b");
  await addB.getByRole("button", { name: "保存配置" }).click();
  const backup = region.getByRole("article", { name: "备用模型" });
  await backup.getByRole("button", { name: "启用", exact: true }).waitFor();
  assert.equal(outbound.at(-1)[2].api_key, secretB);
  assert.equal(outbound.at(-1)[2].base_url, service);
  assert.equal(await first.getByText("使用中", { exact: true }).count(), 1);

  const toggle = backup.getByRole("button", { name: "启用", exact: true });
  await toggle.click();
  await region.getByRole("alert").getByText("暂时无法启用该配置").waitFor();
  assert.equal(await first.getByText("使用中", { exact: true }).count(), 1);
  await toggle.click();
  await backup.getByText("使用中", { exact: true }).waitFor();
  assert.deepEqual(outbound.at(-1), ["POST", routeBase + "/backup/activate", null]);
  assert.equal(outbound.some(([, path]) => path.endsWith("/check")), false);
  await backup.getByRole("button", { name: "测试", exact: true }).click();
  await region.getByText("「备用模型」连接验证成功。").waitFor();
  assert.deepEqual(outbound.at(-1), ["POST", routeBase + "/backup/check", null]);

  await backup.getByRole("button", { name: "编辑", exact: true }).click();
  const edit = page.getByRole("dialog", { name: "编辑模型配置", exact: true });
  assert.equal(await edit.getByLabel("API 密钥").inputValue(), "");
  await edit.getByRole("button", { name: "读取可用模型" }).click();
  await edit.getByLabel("选择服务商模型").selectOption("model-b2");
  assert.deepEqual(outbound.at(-1), ["POST", "/me/model/list", { base_url: service, profile_id: "backup" }]);
  await edit.getByRole("button", { name: "保存配置" }).click();
  await backup.getByText("model-b2", { exact: true }).waitFor();
  assert.deepEqual(outbound.at(-1), ["PATCH", routeBase + "/backup", { model: "model-b2" }]);
  await backup.getByRole("button", { name: "编辑", exact: true }).click();
  await edit.getByLabel("模型服务 URL").fill(otherService);
  await edit.getByText("服务 URL 已更改，请输入新服务的密钥。").waitFor();
  assert.equal(await edit.getByRole("button", { name: "读取可用模型" }).isDisabled(), true);
  assert.equal(await edit.getByRole("button", { name: "保存配置" }).isDisabled(), true);
  await edit.getByLabel("API 密钥").fill(secretC);
  await edit.getByRole("button", { name: "保存配置" }).click();
  await backup.getByText(otherService, { exact: true }).waitFor();
  assert.deepEqual(outbound.at(-1), ["PATCH", routeBase + "/backup",
    { base_url: otherService, api_key: secretC }]);

  await page.reload();
  await page.goto(origin + "/settings");
  await page.getByRole("dialog", { name: "设置", exact: true }).getByRole("button", { name: "模型", exact: true }).click();
  await backup.getByText("使用中", { exact: true }).waitFor();
  const browserText = await page.evaluate(() => document.body.innerText + JSON.stringify([localStorage, sessionStorage]));
  assert.ok(![secretA, secretB, secretC].some(value => browserText.includes(value)));
  if (evidence) await page.screenshot({ path: evidence + "/模型配置列表-904.png", animations: "disabled" });

  await backup.getByRole("button", { name: "删除", exact: true }).click();
  const confirm = page.getByRole("dialog", { name: "删除模型配置", exact: true });
  await confirm.getByText("删除当前配置后，普通文本聊天和 Dara 对话需要重新启用个人模型。系统不会自动启用其他服务。").waitFor();
  await confirm.getByRole("button", { name: "取消", exact: true }).click();
  await backup.getByText("使用中", { exact: true }).waitFor();
  await backup.getByRole("button", { name: "删除", exact: true }).click();
  await confirm.getByRole("button", { name: "确认删除", exact: true }).click();
  await region.getByText("当前没有启用的个人模型。", { exact: false }).waitFor();
  assert.equal(await region.getByText("使用中", { exact: true }).count(), 0);
  await first.getByRole("button", { name: "启用", exact: true }).waitFor();
  assert.deepEqual(outbound.at(-1), ["DELETE", routeBase + "/backup", null]);
});

test("legacy and mobile views keep the active model visible after load retry", async t => {
  let loads = 0;
  const legacy = profile("legacy", "原有配置", "some-continuously-long-model-id-for-browser-layout-testing-no-horizontal-overflow");
  const page = await context(t, { width: 390, height: 844 }, (path, request) => {
    if (path !== routeBase) return;
    assert.equal(request.method(), "GET");
    loads++;
    return loads === 1 ? { status: 503, json: { message: "暂时无法读取模型" } }
      : { json: { enabled: true, active_id: legacy.id, selection_required: false, items: [legacy] } };
  });
  const region = await openModels(page);
  await region.getByRole("alert").getByText("暂时无法读取模型").waitFor();
  await region.getByRole("button", { name: "重新读取模型设置" }).click();
  const card = region.getByRole("article", { name: "原有配置" });
  await card.getByText("使用中", { exact: true }).waitFor();
  assert.equal(await region.evaluate(el => el.scrollWidth <= el.clientWidth), true);
  await card.getByRole("button", { name: "编辑", exact: true }).click();
  const edit = page.getByRole("dialog", { name: "编辑模型配置", exact: true });
  assert.equal(await edit.getByLabel("模型名称（API ID）").inputValue(), legacy.model);
  assert.equal(await edit.getByLabel("API 密钥").inputValue(), "");
  assert.equal(await edit.evaluate(el => el.getBoundingClientRect().width <= innerWidth && el.scrollWidth <= el.clientWidth), true);
  if (evidence) await page.screenshot({ path: evidence + "/编辑模型配置-390.png", animations: "disabled" });
});
