import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_FEISHU_WEB_ORIGIN;
const live = process.env.DARA_FEISHU_REAL_ORIGIN;
const first = { id: "fixture_a", title: "私聊原会话", kind: "ordinary" };
const second = { id: "fixture_b", title: "第二会话", kind: "ordinary" };
const dara = { id: "fixture_dara", title: "Dara", kind: "dara" };
const button = (where, name) => where.getByRole("button", { name, exact: true });
const dialog = page => page.getByRole("dialog", { name: "发送到飞书" });
const history = page => page.getByRole("region", { name: "飞书发送记录" });
const visible = location => location.waitFor({ state: "visible" });
const hidden = location => location.waitFor({ state: "hidden" });
let browser;

before(async () => { browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM }); });
after(async () => { await browser?.close(); });

async function context(t, token) {
  const context = await browser.newContext();
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  await page.addInitScript(value => {
    if (!sessionStorage.getItem("dara-feishu-qa-started")) {
      sessionStorage.setItem("dara-feishu-qa-started", "1");
      sessionStorage.setItem("daraos-harness-session", value);
    }
  }, token);
  return page;
}

async function mocked(t, { available = true, supported = true, initial = "/chat/" + first.id } = {}) {
  assert.ok(origin, "DARA_FEISHU_WEB_ORIGIN must use the isolated QA origin.");
  const page = await context(t, "qa-feishu-owner");
  const records = new Map();
  const calls = [];
  const state = { loseReply: false, available };
  let next = 0;
  await page.route("**/api/harness/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/api\/harness/, "");
    const method = request.method();
    const owner = request.headers().authorization === "Bearer qa-feishu-owner";
    const json = (data, status = 200) => route.fulfill({ json: data, status });
    if (path === "/auth/feishu/session" || path === "/me/browser-session") return json({ enabled: false, available: false });
    if (path === "/me") return json({ nickname: owner ? "飞书验收" : "其他账号", use_memory: false });
    if (path === "/me/session") return json({ account_id: owner ? "qa-feishu" : "other", login_method: "bearer" });
    if (path === "/dialogue/skills") return json({
      items: [{ id: "table_analysis", label: "表格分析", enabled: true, mode: "analysis" }],
      ...(supported ? { feishu_chat_sends: 1 } : {}),
    });
    if (path === "/projects") return json({ items: [] });
    if (path === "/conversations" && method === "GET") return json({ items: owner ? [first, second] : [second] });
    if (path === "/conversations" && method === "POST") {
      calls.push(["open"]);
      return json({ ...second, title: "飞书发送" }, 201);
    }
    if (path === "/conversations/dara") return json(dara);
    const match = /^\/conversations\/([^/]+)(.*)$/.exec(path);
    if (!match) return json({}, 404);
    const [, id, subpath] = match;
    if (!subpath) return json([first, second, dara].find(conversation => conversation.id === id));
    if (subpath === "/messages" && method === "GET") return json({ items: [], version: 0 });
    if (subpath === "/messages" && method === "POST") {
      calls.push(["ordinary", id, request.postDataJSON().text]);
      return json({ message_id: "user1", reply_id: "assistant1", task_id: "mock-task" }, 202);
    }
    if (subpath === "/attachments" && method === "POST") {
      calls.push(["attachment", id, url.searchParams.get("filename")]);
      return json({ id: "att_fixture" }, 201);
    }
    if (subpath === "/feishu-sends" && method === "GET") {
      if (!owner && id === first.id) return json({}, 404);
      const exact = url.searchParams.get("send_id");
      if (exact) calls.push(["exact", id, exact]);
      return json({
        available: state.available, unavailable_reason: state.available ? null : "请在设置的飞书页选择本人机器人。",
        items: Array.from(records.values()).filter(row => row.conversation_id === id && (!exact || row.id === exact)).reverse(),
        before: null,
      });
    }
    if (subpath === "/feishu-sends" && method === "POST") {
      const payload = request.postDataJSON();
      assert.deepEqual(Object.keys(payload), ["text"]);
      assert.ok(request.headers()["idempotency-key"]);
      calls.push(["preview", id, payload.text]);
      if (!state.available) return json({ message: "请在设置的飞书页选择已验证的本人私聊机器人。" }, 409);
      const row = {
        id: "preview-" + ++next, conversation_id: id, text: payload.text,
        target: { bot_name: "验收机器人", recipient_label: "已验证本人私聊 · …tion" },
        status: "pending_confirmation", reason: null, receipt_ref: null, confirmation_token: "mock-confirmation",
        created_at: "2030-01-01T00:00:00Z", updated_at: "2030-01-01T00:00:00Z", expires_at: "2030-01-01T00:05:00Z",
      };
      records.set(row.id, row);
      return json(row);
    }
    const operation = /^\/feishu-sends\/([^/]+)\/(confirm|cancel)$/.exec(subpath);
    if (operation && method === "POST") {
      const [, idFromPath, action] = operation;
      const row = records.get(idFromPath);
      assert.equal(row.conversation_id, id);
      assert.ok(request.headers()["idempotency-key"]);
      calls.push([action, id, row.id]);
      if (action === "confirm") {
        assert.deepEqual(request.postDataJSON(), { confirmation_token: "mock-confirmation" });
        if (state.loseReply) {
          row.status = "unknown";
          row.reason = "receipt_unconfirmed";
          row.confirmation_token = null;
          return route.abort();
        }
        row.status = "succeeded";
        row.receipt_ref = "om_fixture";
      } else row.status = "cancelled";
      row.confirmation_token = null;
      return json(row);
    }
    return json({}, 404);
  });
  await page.goto(origin + initial);
  await visible(button(page, "飞书验收的个人设置"));
  return { page, calls, state };
}

async function ask(page, text) {
  await page.getByRole("textbox", { name: "消息" }).fill(text);
  await button(page, "发送").click();
}

test("standalone Feishu commands open a preview, questions and referenced text stay in chat", async t => {
  const { page, calls } = await mocked(t);
  await ask(page, "给飞书发你好");
  await visible(dialog(page).getByText("待本人确认"));
  assert.equal(await dialog(page).locator("pre").textContent(), "你好");
  assert.deepEqual(calls, [["preview", first.id, "你好"]]);
  await button(dialog(page), "取消预览").click();
  await visible(dialog(page).getByText("已取消", { exact: true }));
  await button(dialog(page), "关闭弹窗").click();

  const body = " 完整第二行\n原样 🙂 ";
  await ask(page, "给飞书发：" + body);
  await visible(dialog(page).getByText("待本人确认"));
  assert.equal(await dialog(page).locator("pre").textContent(), body);
  assert.equal(calls.filter(call => call[0] === "confirm").length, 0);
  await button(dialog(page), "关闭弹窗").click();

  for (const question of ["怎么给飞书发你好？", "给飞书发你好可以吗", "给飞书发送怎么操作", "「给飞书发送：你好」"]) {
    const received = page.waitForRequest(req => req.method() === "POST" && req.url().includes("/messages"));
    await ask(page, question);
    await received;
    await hidden(dialog(page));
  }
  await page.getByLabel("选择引用文本文件").setInputFiles({
    name: "引用.md", mimeType: "text/markdown", buffer: Buffer.from("外部内容"),
  });
  await ask(page, "给飞书发你好");
  const quote = page.getByRole("dialog", { name: /发送.*引用|确认发送/ }).filter({ hasText: /外部内容/ });
  await visible(quote);
  await button(quote, "关闭弹窗").click();
  await button(page, "移除文本引用").click();
  await page.getByLabel("选择本机数据表").setInputFiles({
    name: "附上的表.csv", mimeType: "text/csv", buffer: Buffer.from("项目,数量\nA,1\n"),
  });
  const ordinaryWithFile = page.waitForRequest(req => req.method() === "POST" && req.url().includes("/messages"));
  await ask(page, "给飞书发你好");
  assert.deepEqual((await ordinaryWithFile).postDataJSON().attachment_ids, ["att_fixture"]);
  await hidden(dialog(page));
  assert.equal(calls.filter(call => call[0] === "preview").length, 2);
});

test("manual send preserves an existing draft and queries the exact receipt after a lost response", async t => {
  const { page, calls, state } = await mocked(t);
  await page.getByRole("textbox", { name: "消息" }).fill("未发送的原对话草稿");
  await button(page, "发到飞书").click();
  await page.getByLabel("发送文案").fill("明确的私聊文案");
  await button(dialog(page), "预览发送").click();
  await visible(dialog(page).getByText("待本人确认"));
  assert.equal(calls.filter(call => call[0] === "confirm").length, 0);
  state.loseReply = true;
  await button(dialog(page), "确认发送").dblclick();
  await visible(dialog(page).getByText(/未收到原操作回执/));
  assert.equal(await button(dialog(page), "确认发送").count(), 0);
  await button(dialog(page), "查询原回执").click();
  await visible(dialog(page).getByText("送达未知", { exact: true }));
  assert.equal(calls.filter(call => call[0] === "confirm").length, 1);
  assert.equal(calls.filter(call => call[0] === "exact").length, 1);
  await button(dialog(page), "关闭弹窗").click();
  assert.equal(await page.getByRole("textbox", { name: "消息" }).inputValue(), "未发送的原对话草稿");
  await page.getByRole("link", { name: second.title, exact: true }).click();
  await hidden(history(page).getByText("明确的私聊文案"));
  await page.getByRole("link", { name: first.title, exact: true }).click();
  await visible(history(page).getByText("送达未知", { exact: true }));
  await page.reload();
  // Product reload returns to home. Re-enter the original conversation.
  await page.getByRole("link", { name: first.title, exact: true }).click();
  await button(history(page), "查看发送回执").click();
  await visible(dialog(page).getByText("送达未知", { exact: true }));
  assert.equal(calls.filter(call => call[0] === "confirm").length, 1);
  await page.evaluate(() => sessionStorage.setItem("daraos-harness-session", "qa-feishu-other"));
  await page.goto(origin + "/chat/" + second.id);
  await visible(button(page, "其他账号的个人设置"));
  await hidden(page.getByText("明确的私聊文案"));
});

test("old bundles keep ordinary chat, unbound users see settings without losing their draft", async t => {
  const legacy = await mocked(t, { supported: false });
  const ordinary = legacy.page.waitForRequest(req => req.method() === "POST" && req.url().includes("/messages"));
  await ask(legacy.page, "给飞书发你好");
  await ordinary;
  assert.equal(await button(legacy.page, "发到飞书").count(), 0);
  assert.equal(legacy.calls.filter(call => call[0] === "preview").length, 0);
  const unbound = await mocked(t, { available: false });
  await ask(unbound.page, "给飞书发你好");
  await visible(dialog(unbound.page).getByRole("alert").getByText(/选择已验证/));
  await button(dialog(unbound.page), "打开飞书设置").click();
  await visible(unbound.page.getByRole("dialog", { name: "设置", exact: true }));
  assert.equal(await unbound.page.getByRole("textbox", { name: "消息" }).inputValue(), "给飞书发你好");
  assert.equal(unbound.calls.filter(call => call[0] === "confirm").length, 0);
});

test("production React calls the authenticated loopback API and reads the real connector receipt", { skip: !live }, async t => {
  const page = await context(t, "qa-feishu-live");
  await page.goto(live);
  await visible(button(page, "飞书实跑的个人设置"));
  await visible(button(page, "发到飞书"));
  // Start with no conversation. The product opens one and stores the preview there.
  const body = "  真人未收到，合成验收\n第二行  ";
  await ask(page, "给飞书发送：" + body);
  await visible(dialog(page).getByText("待本人确认"));
  assert.equal(await dialog(page).locator("pre").textContent(), body);
  assert.equal((await (await page.request.get(live + "/qa/provider")).json()).count, 0);
  await button(dialog(page), "确认发送").click();
  await visible(dialog(page).getByText("飞书已受理", { exact: true }));
  await visible(dialog(page).getByText("om_browser_fixture"));
  const provider = await (await page.request.get(live + "/qa/provider")).json();
  assert.deepEqual(provider, { count: 1, text: body });
  const original = page.url();
  await button(dialog(page), "关闭弹窗").click();
  await page.goto(original);
  await button(history(page), "查看发送回执").click();
  await visible(dialog(page).getByText("om_browser_fixture"));
  await button(dialog(page), "查询原回执").click();
  await visible(dialog(page).getByText("om_browser_fixture"));
  assert.equal((await (await page.request.get(live + "/qa/provider")).json()).count, 1);
});
