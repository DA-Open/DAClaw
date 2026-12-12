import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { setTimeout as delay } from "node:timers/promises";
import { after, before, test } from "node:test";
import process from "node:process";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5178";
let browser;

before(async () => { browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM }); });
after(async () => { await browser?.close(); });

test("data expert keeps synthetic artifacts in the demo turn and never assigns them to a selected file", async () => {
  const context = await browser.newContext();
  try {
    const page = await context.newPage();
    await page.goto(origin + "/data-agent");
    await page.waitForURL("**/?skill=data");
    const addTable = page.getByRole("button", { name: "添加数据表" });
    const sendButton = page.getByRole("button", { name: "发送", exact: true });
    await addTable.click();
    await page.getByRole("button", { name: /演示订单表/ }).click();
    await sendButton.click();
    await page.getByText(/5 单，总收入 760 元，整体客单价 152 元/).waitFor();
    const artifacts = page.getByRole("region", { name: "本轮演示产物" });
    assert.deepEqual(await artifacts.getByRole("button").allTextContents(), ["血缘图", "结构化表", "HTML 报告", "仪表板"]);
    await artifacts.getByRole("button", { name: "结构化表" }).click();
    await page.getByRole("table").getByRole("cell", { name: "400", exact: true }).waitFor();
    await page.keyboard.press("Escape");
    await waitToSave(page, store => store.chats.some(chat => chat.turns[0]?.status === "ready"));
    await page.reload();
    await artifacts.waitFor();

    await page.getByRole("button", { name: "新对话" }).click();
    await page.getByRole("button", { name: "数据专家", exact: true }).click();
    await addTable.click();
    await page.locator('input[type="file"]').setInputFiles({
      name: "local-orders.csv", mimeType: "text/csv", buffer: Buffer.from("shop,revenue\nexample,1"),
    });
    await page.getByRole("textbox", { name: "消息" }).fill("分析本机文件");
    await sendButton.click();
    await page.getByText(/未读取或分析这张表/).waitFor();
    assert.equal(await artifacts.count(), 0);
  } finally {
    await context.close();
  }
});

test("research keeps the shared shell and legacy synthesis history within the primary demo identity", async () => {
  const context = await browser.newContext();
  try {
    const page = await context.newPage();
    await page.route("**/api/da/tables", route => route.fulfill({ status: 503 }));
    await page.addInitScript(() => {
      localStorage.setItem("daclaw.synth.history.v1", JSON.stringify([{
        id: "legacy", at: 100, label: "原账号合成记录", mode: "table", result: { ok: true },
      }]));
    });
    await page.goto(origin + "/research/synthesis");
    await page.getByText(/暂时无法读取已连接表/).waitFor();
    await page.getByRole("button", { name: "切换深色" }).click();
    const workspace = page.locator(".dara-workspace");
    assert.equal(await workspace.evaluate(element => getComputedStyle(element).backgroundColor), "rgb(0, 0, 0)");
    await page.getByRole("button", { name: /^历史/ }).click();
    await page.getByRole("button", { name: /原账号合成记录/ }).waitFor();
    await page.getByRole("button", { name: "账号菜单，演示账号 A" }).click();
    await page.getByRole("button", { name: "添加账号", exact: true }).click();
    await page.getByRole("button", { name: "添加演示账号 B" }).click();
    await page.getByRole("button", { name: "账号菜单，演示账号 B" }).waitFor();
    assert.equal(new URL(page.url()).pathname, "/research/synthesis");
    assert.equal(await workspace.evaluate(element => getComputedStyle(element).backgroundColor), "rgb(255, 255, 255)");
    await page.getByRole("button", { name: "历史", exact: true }).click();
    await page.getByText("暂无历史", { exact: true }).waitFor();
    await page.getByRole("link", { name: "返回聊天" }).click();
    await page.waitForURL(origin + "/");
  } finally {
    await context.close();
  }
});

async function send(page, text) {
  const input = page.getByRole("textbox", { name: "消息" });
  await input.fill(text);
  await input.press("Enter");
}

async function rename(page, name) {
  await page.getByRole("button", { name: /修改 Dara 名称/ }).press("Enter");
  const input = page.getByRole("textbox", { name: "Dara 名称" });
  await input.fill(name);
  await input.press("Enter");
}

const persisted = (page, key = "current") => page.evaluate(key => new Promise((resolve, reject) => {
  const request = indexedDB.open("daraos-chat");
  request.onsuccess = () => {
    const db = request.result;
    const tx = db.transaction("workspace", "readonly");
    const record = tx.objectStore("workspace").get(key);
    tx.oncomplete = () => { db.close(); resolve(record.result ?? null); };
    tx.onabort = () => { db.close(); reject(tx.error); };
  };
  request.onerror = () => reject(request.error);
}), key);

async function waitToSave(page, matches, key) {
  for (let attempt = 0; attempt < 60; attempt++) {
    const record = await persisted(page, key);
    if (record && matches(record.store)) return record;
    await delay(75);
  }
  assert.fail("IndexedDB did not contain the expected committed chat record.");
}

test("renaming from a stale tab keeps a turn already saved in the other tab", async () => {
  const context = await browser.newContext();
  try {
    const a = await context.newPage();
    const b = await context.newPage();
    // Suppress refresh notifications to exercise the transaction, even if a tab has stale UI.
    await b.addInitScript(() => {
      Object.defineProperty(window, "BroadcastChannel", { value: undefined });
      window.addEventListener("focus", event => event.stopImmediatePropagation(), true);
    });
    await Promise.all([a.goto(origin + "/chat/dara"), b.goto(origin + "/chat/dara")]);
    await send(a, "窗口甲");
    await waitToSave(a, state => state.dara.turns.some(turn => turn.question === "窗口甲" && turn.status === "ready"));
    assert.equal(await b.getByText("窗口甲", { exact: true }).count(), 0);
    await rename(b, "合成新名");
    await waitToSave(b, state => state.dara.title === "合成新名");
    await b.reload();
    await b.getByRole("link", { name: "合成新名", exact: true }).waitFor({ timeout: 5000 });
    await b.getByText("窗口甲", { exact: true }).waitFor({ timeout: 5000 });
  } finally {
    await context.close();
  }
});

test("concurrent sends from two tabs retain both turns and update both views", async () => {
  const context = await browser.newContext();
  try {
    const a = await context.newPage();
    const b = await context.newPage();
    await Promise.all([a.goto(origin + "/chat/dara"), b.goto(origin + "/chat/dara")]);
    await Promise.all([send(a, "甲的独立发言"), send(b, "乙的独立发言")]);
    const record = await waitToSave(a, state => state.dara.turns.length === 2 && state.dara.turns.every(turn => turn.status === "ready"));
    assert.deepEqual(record.store.dara.turns.map(turn => turn.question).sort(), ["乙的独立发言", "甲的独立发言"]);
    await a.getByText("乙的独立发言", { exact: true }).waitFor({ timeout: 5000 });
    await b.getByText("甲的独立发言", { exact: true }).waitFor({ timeout: 5000 });
    await b.reload();
    await b.getByText("甲的独立发言", { exact: true }).waitFor({ timeout: 5000 });
    await b.getByText("乙的独立发言", { exact: true }).waitFor({ timeout: 5000 });
  } finally {
    await context.close();
  }
});

test("quota failure keeps the pending edits and all committed or legacy chat data", async () => {
  const context = await browser.newContext();
  try {
    const page = await context.newPage();
    await page.addInitScript(() => {
      if (!localStorage.getItem("daraos-chat-v1")) {
        localStorage.setItem("daraos-chat-v1", JSON.stringify({
          groups: [],
          chats: [{ id: "old", title: "旧合成会话", turns: [], updated: 10 }],
        }));
      }
      const put = IDBObjectStore.prototype.put;
      IDBObjectStore.prototype.put = function (...args) {
        if (window.failDaraStorage && this.name === "workspace") throw new DOMException("Test quota failure", "QuotaExceededError");
        return put.apply(this, args);
      };
    });
    await page.goto(origin + "/chat/dara");
    await page.getByRole("link", { name: "旧合成会话" }).waitFor({ timeout: 5000 });
    await send(page, "先前的合成记录");
    const committed = await waitToSave(page, state => state.dara.turns[0]?.status === "ready");
    await page.evaluate(() => { window.failDaraStorage = true; });
    await rename(page, "尚未保存的新名");
    const warning = page.getByRole("alert").filter({ hasText: "这次更改尚未保存，刷新可能丢失。" });
    await warning.waitFor({ timeout: 5000 });
    await send(page, "谢谢，合成配额测试");
    await page.getByText(/不客气/).waitFor({ timeout: 5000 });
    assert.deepEqual(await persisted(page), committed);
    assert.equal(await page.locator(".dara-turn").count(), 2);
    await page.evaluate(() => { window.failDaraStorage = false; });
    await warning.getByRole("button", { name: "重试保存" }).click();
    await warning.waitFor({ state: "hidden", timeout: 5000 });
    await waitToSave(page, state => state.dara.title === "尚未保存的新名" && state.dara.turns.length === 2);
    await page.reload();
    await page.getByRole("link", { name: "尚未保存的新名", exact: true }).waitFor({ timeout: 5000 });
    assert.equal(await page.locator(".dara-turn").count(), 2);
    assert.equal((await persisted(page)).store.chats[0].title, "旧合成会话");
  } finally {
    await context.close();
  }
});

test("demo identities keep their own conversation and list the last saved name and avatar in both switchers", async () => {
  const context = await browser.newContext();
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(6000);
    await page.goto(origin + "/");
    await send(page, "甲账号的普通历史");
    await waitToSave(page, state => state.chats[0]?.turns[0]?.status === "ready");
    const privatePath = new URL(page.url()).pathname;
    await page.getByRole("link", { name: "Dara", exact: true }).click();
    await rename(page, "甲的合成伙伴");
    await send(page, "甲账号的 Dara 历史");
    await waitToSave(page, state => state.dara.turns[0]?.status === "ready");
    await page.getByRole("button", { name: "设置", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "设置" });
    await dialog.getByRole("textbox", { name: "昵称", exact: true }).fill("栀子测试");
    const png = await page.evaluate(() => {
      const canvas = document.createElement("canvas");
      canvas.width = canvas.height = 24;
      const graphics = canvas.getContext("2d");
      graphics.fillStyle = "#076b64";
      graphics.fillRect(0, 0, 24, 24);
      graphics.fillStyle = "#fbf9f4";
      graphics.fillRect(6, 6, 12, 12);
      return canvas.toDataURL().split(",")[1];
    });
    await dialog.getByLabel("选择本地头像").setInputFiles({ name: "synthetic.png", mimeType: "image/png", buffer: Buffer.from(png, "base64") });
    await dialog.getByRole("button", { name: "完成", exact: true }).click();
    await waitToSave(page, state => state.profile?.name === "栀子测试" && !!state.profile.avatar);
    await dialog.getByRole("button", { name: "关闭弹窗" }).click();

    const trigger = page.getByRole("button", { name: /账号菜单，/ });
    await trigger.click();
    const menu = page.getByRole("group", { name: "账号菜单" });
    await menu.getByRole("button", { name: "添加账号", exact: true }).click();
    await menu.getByText("添加本地演示身份。无需登录。", { exact: true }).waitFor();
    await menu.getByRole("button", { name: "添加演示账号 B" }).click();
    await page.getByRole("button", { name: "账号菜单，演示账号 B" }).waitFor();
    assert.equal(await page.getByText("甲账号的 Dara 历史", { exact: true }).count(), 0);
    assert.equal(await page.getByRole("link", { name: "甲的合成伙伴", exact: true }).count(), 0);
    await rename(page, "乙的合成伙伴");
    await send(page, "乙账号的 Dara 历史");
    await waitToSave(page, state => state.dara.turns[0]?.status === "ready", "account:secondary");
    await page.reload();
    await page.getByRole("link", { name: "乙的合成伙伴", exact: true }).waitFor();
    await page.getByText("乙账号的 Dara 历史", { exact: true }).waitFor();
    await page.goto(origin + privatePath);
    await page.getByText(/这段对话在此浏览器中不可用/).waitFor();
    assert.equal(await page.getByText("甲账号的普通历史", { exact: true }).count(), 0);

    await trigger.click();
    await menu.getByRole("button", { name: "切换账号", exact: true }).click();
    const candidate = menu.getByRole("button", { name: /栀子测试/ });
    await candidate.locator("img").waitFor();
    assert.equal(await candidate.locator("img").getAttribute("src"), "data:image/png;base64," + png);
    await trigger.click();

    await page.getByRole("button", { name: "设置", exact: true }).click();
    await dialog.getByRole("button", { name: "账号管理", exact: true }).click();
    const settingsCandidate = dialog.getByRole("button", { name: /栀子测试/ });
    await settingsCandidate.locator("img").waitFor();
    assert.equal(await settingsCandidate.locator("img").getAttribute("src"), "data:image/png;base64," + png);
    await settingsCandidate.click();
    await page.getByRole("link", { name: "甲账号的普通历史", exact: true }).waitFor();
    await page.getByRole("link", { name: "甲的合成伙伴", exact: true }).click();
    await page.getByText("甲账号的 Dara 历史", { exact: true }).waitFor();
    assert.equal(await page.getByText("乙账号的 Dara 历史", { exact: true }).count(), 0);
  } finally {
    await context.close();
  }
});

test("a version 1 workspace supplies only identity summaries to the version 2 switcher", async () => {
  const context = await browser.newContext();
  try {
    const page = await context.newPage();
    await page.goto(origin + "/daraos-wordmark-gradient.png");
    await page.evaluate(() => new Promise((resolve, reject) => {
      const open = indexedDB.open("daraos-chat", 1);
      open.onupgradeneeded = () => {
        const records = open.result.createObjectStore("workspace");
        for (const [key, name] of [["current", "旧甲摘要"], ["account:secondary", "旧乙摘要"]]) {
          records.put({ revision: 1, store: {
            chats: [{ id: "ordinary", title: "合成私有历史", updated: 1, turns: [] }],
            groups: [],
            dara: { id: "dara", title: "旧 Dara", updated: 0, turns: [] },
            profile: { name, appearance: "light", shortcuts: [] },
          } }, key);
        }
      };
      open.onsuccess = () => { open.result.close(); resolve(); };
      open.onerror = () => reject(open.error);
    }));
    await page.goto(origin + "/");
    await page.getByRole("button", { name: "账号菜单，旧甲摘要" }).click();
    const menu = page.getByRole("group", { name: "账号菜单" });
    await menu.getByRole("button", { name: "切换账号", exact: true }).click();
    await menu.getByRole("button", { name: /旧乙摘要/ }).waitFor({ timeout: 5000 });
    const summary = await page.evaluate(() => new Promise((resolve, reject) => {
      const open = indexedDB.open("daraos-chat");
      open.onsuccess = () => {
        const db = open.result;
        const tx = db.transaction("identities", "readonly");
        const entry = tx.objectStore("identities").get("secondary");
        tx.oncomplete = () => { db.close(); resolve(entry.result); };
        tx.onabort = () => { db.close(); reject(tx.error); };
      };
      open.onerror = () => reject(open.error);
    }));
    assert.equal(summary.name, "旧乙摘要");
    assert.ok(Object.keys(summary).every(key => key === "name" || key === "avatar"));
  } finally {
    await context.close();
  }
});

test("320 px and 390 px toolbars fit and both skill picker and send can be tapped", async () => {
  for (const width of [320, 390]) {
    const context = await browser.newContext({ viewport: { width, height: 844 }, isMobile: true, hasTouch: true });
    try {
      const page = await context.newPage();
      await page.goto(origin + "/");
      const more = page.getByRole("button", { name: "更多技能", exact: true });
      const sendButton = page.getByRole("button", { name: "发送", exact: true });
      const composer = page.locator(".dara-composer");
      for (const item of [more, sendButton, composer, page.getByRole("textbox", { name: "消息" })]) {
        const rect = await item.boundingBox();
        assert.ok(rect && rect.x >= 0 && rect.x + rect.width <= width + 1, JSON.stringify(rect));
      }
      const rect = await composer.boundingBox();
      assert.ok(Math.abs(rect.x + rect.width / 2 - width / 2) < 1);
      await more.tap();
      await page.getByRole("group", { name: "更多技能" }).getByRole("button", { name: "帮我写作" }).tap();
      await page.getByRole("textbox", { name: "消息" }).fill("合成写作用例");
      await sendButton.tap();
      await page.getByText(/已记录「帮我写作」的选择/).waitFor({ timeout: 5000 });
    } finally {
      await context.close();
    }
  }
});
