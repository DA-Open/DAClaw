import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN;
const dara = { id: "dara-owned", kind: "dara", title: "你的 Dara", pinned: false, new_reminders: 1 };
const other = { id: "ordinary", kind: "ordinary", title: "普通测试对话", pinned: false };
const old = { id: "older-answer", kind: "assistant", status: "succeeded", version: 1, position: 1, text: "旧 Dara 回答" };
const otherMessage = { ...old, id: "other-message", text: "普通对话原有消息" };
const oldReceipt = { id: "feishu-old", conversation_id: dara.id, status: "succeeded", text: "原飞书发送记录" };
const button = (where, name) => where.getByRole("button", { name, exact: true });
let browser;

before(async () => { browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM }); });
after(async () => { await browser?.close(); });

async function fixture(t, path = "/chat/dara") {
  const context = await browser.newContext();
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(9000);
  await page.addInitScript(() => sessionStorage.setItem("daraos-harness-session", "u3-synthetic"));
  const state = { messages: [old], clears: 0, cleared: false, sent: [], fullReads: 0, feishuReads: 0 };
  let clearResult, staleRead;
  await page.route("**/api/harness/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const endpoint = url.pathname.slice("/api/harness".length);
    const method = request.method();
    const base = "/conversations/" + dara.id;
    if (endpoint === base + "/clear" && method === "POST") {
      assert.equal(request.postData(), null);
      state.clears++;
      const gate = clearResult;
      clearResult = undefined;
      gate?.started.resolve();
      const reply = gate ? await gate.result.promise : { cleared: true };
      if (reply.cleared) {
        state.messages = [];
        state.cleared = true;
      }
      return route.fulfill({ status: reply.status ?? 200, json: reply });
    }
    if (endpoint === base + "/messages") {
      if (method === "POST") {
        const body = request.postDataJSON();
        state.sent.push(body);
        const next = { id: "new-user", kind: "user", position: 2, version: 2, text: body.text };
        state.messages.push(next);
        return route.fulfill({ status: 202, json: { message_id: next.id, reply_id: "new-reply", task_id: "new-task" } });
      }
      if (!url.searchParams.has("after")) state.fullReads++;
      if (url.searchParams.has("after") && staleRead) {
        const gate = staleRead;
        staleRead = undefined;
        gate.started.resolve();
        await gate.result.promise;
        // The app may have cancelled this socket by the time the stale server responds.
        await route.fulfill({ json: { items: [old], after: "old-after" } }).catch(() => {});
        gate.delivered.resolve();
        return;
      }
      return route.fulfill({ json: { items: state.messages, after: state.cleared ? "fresh" : "old-after" } });
    }
    if (endpoint === base + "/feishu-sends") {
      state.feishuReads++;
      return route.fulfill({ json: { items: state.cleared ? [] : [oldReceipt], available: true, before: null } });
    }
    const replies = {
      "/auth/feishu/session": { enabled: false },
      "/me/session": { account_id: "u3-account", login_method: "bearer" },
      "/me": { nickname: "清理验收", use_memory: true },
      "/projects": { items: [] },
      "/dialogue/skills": { items: [], feishu_chat_sends: 1 },
      "/conversations": { items: [other] },
      "/conversations/dara": { ...dara, new_reminders: state.cleared ? 0 : 1 },
      [base]: dara,
      [base + "/browse"]: { new_reminders: state.cleared ? 0 : 1 },
      "/conversations/ordinary": other,
      "/conversations/ordinary/messages": { items: [otherMessage] },
    };
    return route.fulfill(replies[endpoint] ? { json: replies[endpoint] } : { status: 404 });
  });
  await page.goto(origin + path);
  function gate() {
    const next = { started: Promise.withResolvers(), result: Promise.withResolvers(), delivered: Promise.withResolvers() };
    t.after(() => next.result.resolve({ cleared: false }));
    return next;
  }
  return {
    page, state, clear: button(page, "清空历史"), dialog: page.getByRole("dialog", { name: "清空「你的 Dara」对话历史" }),
    pauseClear() { clearResult = gate(); return clearResult; },
    pauseOldTimeline() { staleRead = gate(); return staleRead; },
  };
}

test("Dara presents a two-step clear, keeps an unsent draft, fences old reads, and can send again", { timeout: 25000 }, async t => {
  const f = await fixture(t);
  const draft = f.page.getByRole("textbox", { name: "消息" });
  await f.page.getByText(old.text).waitFor();
  await f.page.getByText(oldReceipt.text).waitFor();
  await draft.fill("还没发送的新草稿");
  await f.clear.click();
  await f.dialog.getByText(/已保存的长期记忆会保留/).waitFor();
  await button(f.dialog, "取消").press("Escape");
  await f.dialog.waitFor({ state: "hidden" });
  assert.equal(f.state.clears, 0);
  assert.equal(await f.page.getByText(old.text).count(), 1);

  const stale = f.pauseOldTimeline();
  await stale.started.promise;
  const clear = f.pauseClear();
  await f.clear.click();
  const confirm = button(f.dialog, "确认清空");
  await confirm.click();
  await clear.started.promise;
  await f.dialog.getByText("正在清空对话历史…").waitFor();
  assert.equal(await confirm.isDisabled(), true);
  assert.equal(await f.page.getByText(oldReceipt.text).count(), 1);
  await confirm.evaluate(node => node.click());
  await f.page.keyboard.press("Escape");
  assert.equal(await f.dialog.isVisible(), true);
  assert.equal(f.state.clears, 1);
  const refreshed = f.page.waitForResponse(response => response.url().includes("/dara-owned/messages") &&
    response.request().method() === "GET" && !response.url().includes("after="));
  clear.result.resolve({ cleared: true });
  await f.page.getByText("对话历史已清空，可以继续发言。").waitFor();
  await refreshed;
  await f.page.getByText(old.text).waitFor({ state: "hidden" });
  await f.page.getByText(oldReceipt.text).waitFor({ state: "hidden" });
  stale.result.resolve();
  await stale.delivered.promise;
  assert.equal(await f.page.getByText(old.text).count(), 0);
  assert.equal(await draft.inputValue(), "还没发送的新草稿");
  const accepted = f.page.waitForResponse(response => response.url().endsWith("/dara-owned/messages") &&
    response.request().method() === "POST" && response.status() === 202);
  await button(f.page, "发送").click();
  await accepted;
  await f.page.getByLabel("对话消息").getByText("还没发送的新草稿").waitFor();
  assert.equal(await draft.inputValue(), "");
  assert.deepEqual(f.state.sent.map(item => item.text), ["还没发送的新草稿"]);
  assert.ok(f.state.fullReads > 1);
});

test("clear keeps the original conversation on failure and retries only after another confirmation", { timeout: 25000 }, async t => {
  const f = await fixture(t);
  await f.page.getByText(old.text).waitFor();
  let clear = f.pauseClear();
  await f.clear.click();
  await button(f.dialog, "确认清空").click();
  await clear.started.promise;
  clear.result.resolve({ status: 503 });
  await f.dialog.getByRole("alert").getByText(/未收到清空确认/).waitFor();
  assert.equal(f.state.clears, 1);
  assert.equal(await f.page.getByText(old.text).count(), 1);
  clear = f.pauseClear();
  await button(f.dialog, "确认清空").click();
  await clear.started.promise;
  clear.result.resolve({ cleared: true });
  await f.page.getByText(/对话历史已清空/).waitFor();
  assert.equal(f.state.clears, 2);
});

test("a late clear receipt leaves an ordinary conversation and its draft untouched", { timeout: 25000 }, async t => {
  const f = await fixture(t, "/chat/ordinary");
  await f.page.getByText(otherMessage.text).waitFor();
  assert.equal(await f.clear.count(), 0);
  await f.page.getByRole("textbox", { name: "消息" }).fill("普通会话仍在编辑");
  await f.page.getByRole("link", { name: "你的 Dara" }).click();
  const clear = f.pauseClear();
  await f.clear.click();
  await button(f.dialog, "确认清空").click();
  await clear.started.promise;
  await f.page.goBack();
  await f.page.getByText(otherMessage.text).waitFor();
  const refreshed = f.page.waitForResponse(response => response.url().endsWith("/conversations/dara"));
  clear.result.resolve({ cleared: true });
  await refreshed;
  assert.equal(await f.page.getByText(otherMessage.text).count(), 1);
  assert.equal(await f.clear.count(), 0);
  assert.equal(await f.page.getByRole("textbox", { name: "消息" }).inputValue(), "普通会话仍在编辑");
  await f.page.getByRole("link", { name: "你的 Dara" }).click();
  await f.page.getByText(/对话历史已清空/).waitFor();
  assert.equal(await f.page.getByText(old.text).count(), 0);
});

test("clear from an anchored message returns to the empty Dara conversation", { timeout: 25000 }, async t => {
  const f = await fixture(t, "/chat/dara?message=older-answer");
  await f.page.getByRole("region", { name: "已定位的原消息" }).waitFor();
  await f.clear.click();
  await button(f.dialog, "确认清空").click();
  await f.page.waitForURL(origin + "/chat/dara");
  await f.page.getByText(/对话历史已清空/).waitFor();
  assert.equal(await f.page.getByText(old.text).count(), 0);
});
