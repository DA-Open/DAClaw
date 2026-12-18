import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN;
let browser;
before(async () => { browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM }); });
after(async () => { await browser?.close(); });

function relay() {
  const received = Promise.withResolvers();
  const outcome = Promise.withResolvers();
  return { received: received.promise, capture: received.resolve, reply: outcome.resolve, outcome: outcome.promise };
}

async function fixture(t, path = "/chat/thread-one") {
  const ctx = await browser.newContext();
  t.after(() => ctx.close());
  const page = await ctx.newPage();
  page.setDefaultTimeout(8000);
  await page.addInitScript(() => sessionStorage.setItem("daraos-harness-session", "u2-synthetic"));
  const messages = new Map();
  if (path.includes("message=history-reply")) {
    messages.set("thread-one", [{ id: "history-reply", kind: "assistant", text: "原来的回答",
      position: 1, version: 1, status: "succeeded" }]);
  }
  const current = {
    "thread-one": { id: "thread-one", kind: "ordinary", title: "延迟对话一", pinned: false },
    "thread-two": { id: "thread-two", kind: "project", title: "延迟项目对话", project_id: "lab", pinned: false },
    dara: { id: "dara", kind: "dara", title: "Dara", pinned: false },
  };
  let nextPost, create, count = 0;
  await page.route("**/api/harness/**", async route => {
    const req = route.request();
    const endpoint = new URL(req.url()).pathname.replace("/api/harness", "");
    if (req.method() === "POST" && endpoint === "/conversations") {
      if (create) {
        const gate = create;
        gate.capture();
        await gate.outcome;
      }
      current["thread-created"] = { id: "thread-created", kind: "ordinary", title: "新建延迟对话", pinned: false };
      await route.fulfill({ status: 201, json: current["thread-created"] });
      return;
    }
    const conversation = endpoint.match(/^\/conversations\/([^/]+)(?:\/(messages))?$/);
    if (conversation?.[2] === "messages") {
      const cid = conversation[1];
      if (req.method() === "POST") {
        const gate = nextPost;
        assert(gate, "Expected just the requested local sends.");
        nextPost = undefined;
        gate.capture({ cid, ...req.postDataJSON(), key: req.headers()["idempotency-key"] });
        const option = await gate.outcome;
        if (option.status === 503) {
          await route.fulfill({ status: 503, json: { error_code: "internal", message: "临时失败，可重试" } });
          return;
        }
        const id = option.id ?? "m-" + (++count);
        await route.fulfill({ status: 202, json: { ...(!option.missingReceipt && { message_id: id }),
          reply_id: "reply-" + id, task_id: "task-" + id } });
        return;
      }
      await route.fulfill({ json: { items: messages.get(cid) ?? [], after: "fixture" } });
      return;
    }
    const responses = {
      "/auth/feishu/session": { enabled: false, remembered: false },
      "/me/session": { account_id: "u2-fixture", login_method: "bearer" },
      "/me": { nickname: "延迟验收", use_memory: false },
      "/projects": { items: [{ id: "lab", name: "延迟项目", pinned: false }] },
      "/conversations": { items: Object.values(current) },
      "/dialogue/skills": { items: [] },
    };
    const payload = responses[endpoint] ?? (conversation && current[conversation[1]]);
    await route.fulfill(payload ? { json: payload } : { status: 404 });
  });
  await page.goto(origin + path);
  const editor = page.getByRole("textbox", { name: "消息" });
  await editor.waitFor();
  return {
    page, editor, send: page.getByRole("button", { name: "发送", exact: true }),
    holdPost() { nextPost = relay(); return nextPost; },
    holdCreation() { create = relay(); return create; },
    canonical(cid, body) {
      messages.set(cid, [...(messages.get(cid) ?? []), {
        ...body, kind: "user", mode: "text", position: (messages.get(cid)?.length ?? 0) + 1, version: 1,
      }]);
    },
  };
}

for (const current of ["/", "/chat/thread-one", "/chat/dara", "/chat/thread-two"]) {
  test("click/Enter shows a bubble before the request returns " + current, async t => {
    const f = await fixture(t, current);
    const create = current === "/" ? f.holdCreation() : undefined;
    const post = f.holdPost();
    const body = "延迟验收 " + current;
    await f.editor.fill(body);
    const start = performance.now();
    if (current === "/chat/dara") await f.editor.press("Enter");
    else await f.send.click();
    const bubble = f.page.getByText(body, { exact: true });
    await bubble.waitFor({ timeout: 600 });
    const visible = Math.round(performance.now() - start);
    assert.equal(await f.editor.inputValue(), "");
    t.diagnostic("click_to_visible_ms=" + visible + " while server held");
    if (create) {
      await create.received;
      create.reply();
    }
    const request = await post.received;
    assert.equal(request.text, body);
    const id = "original-receipt";
    post.reply({ id });
    if (create) await f.page.waitForURL("**/chat/thread-created");
    await bubble.waitFor();
    assert.equal(await bubble.count(), 1);
    f.canonical(request.cid, { id, text: body + "，回读" });
    await f.page.getByText(body + "，回读", { exact: true }).waitFor();
    assert.equal(await bubble.count(), 0);
  });
}

test("失败恢复原草稿，同请求重试；不会覆盖另一会话的新文字", async t => {
  const f = await fixture(t);
  const first = f.holdPost();
  await f.editor.fill("第一次失败后重试");
  await f.send.click();
  const original = await first.received;
  await f.page.getByText("第一次失败后重试", { exact: true }).waitFor();
  first.reply({ status: 503 });
  await f.page.getByRole("alert").filter({ hasText: /临时失败/ }).first().waitFor();
  assert.equal(await f.editor.inputValue(), "第一次失败后重试");
  const retry = f.holdPost();
  await f.send.click();
  assert.equal((await retry.received).key, original.key);
  await f.page.getByText("延迟项目对话", { exact: true }).first().click();
  await f.editor.fill("切换后尚未发送的文字");
  retry.reply({ id: "retry-after-cutover" });
  await f.page.waitForURL("**/chat/thread-two");
  assert.equal(await f.editor.inputValue(), "切换后尚未发送的文字");
  assert.equal(await f.page.getByText("第一次失败后重试", { exact: true }).count(), 0);
});

test("失败和回执只改原输入，保留等待时已输入的新文字", async t => {
  const f = await fixture(t);
  const rejected = f.holdPost();
  await f.editor.fill("较早的原消息");
  await f.send.click();
  const original = await rejected.received;
  await f.editor.fill("留给下一轮的草稿");
  rejected.reply({ status: 503 });
  await f.page.getByRole("alert").filter({ hasText: /临时失败/ }).first().waitFor();
  assert.equal(await f.editor.inputValue(), "留给下一轮的草稿");
  await f.editor.fill("较早的原消息");
  const retry = f.holdPost();
  await f.send.click();
  assert.equal((await retry.received).key, original.key);
  await f.editor.fill("回执期间的后续文字");
  retry.reply({ id: "retry-same-text" });
  await f.page.getByText("已提交", { exact: true }).waitFor();
  assert.equal(await f.editor.inputValue(), "回执期间的后续文字");
});

test("没有消息 ID 的响应不会被当成成功，可以重试同一次发送", async t => {
  const f = await fixture(t);
  await f.editor.fill("没有可关联回执的消息");
  const first = f.holdPost();
  await f.send.click();
  const key = (await first.received).key;
  first.reply({ missingReceipt: true });
  await f.page.getByRole("alert").filter({ hasText: /没有收到消息受理回执/ }).waitFor();
  assert.equal(await f.editor.inputValue(), "没有可关联回执的消息");
  assert.equal(await f.page.getByText("已提交", { exact: true }).count(), 0);
  const retry = f.holdPost();
  await f.send.click();
  assert.equal((await retry.received).key, key);
  retry.reply({ id: "after-missing-receipt" });
  await f.page.getByText("已提交", { exact: true }).waitFor();
});

test("回到首页不会重新出现旧会话已受理的消息", async t => {
  const f = await fixture(t, "/");
  const post = f.holdPost();
  await f.editor.fill("刚才首页提交的文字");
  await f.send.click();
  const row = await post.received;
  post.reply({ id: "accepted-on-home" });
  await f.page.waitForURL("**/chat/thread-created");
  await f.page.getByText(row.text, { exact: true }).waitFor();
  await f.page.getByRole("button", { name: "新对话", exact: true }).click();
  await f.page.waitForURL(origin + "/");
  assert.equal(await f.page.getByText(row.text, { exact: true }).count(), 0);
});

test("从历史回复时保留锚点和回复目标，受理后回到最新消息", async t => {
  const f = await fixture(t, "/chat/thread-one?message=history-reply");
  await f.page.getByRole("region", { name: "已定位的原消息" }).waitFor();
  await f.page.getByRole("button", { name: "回复这条消息" }).click();
  const post = f.holdPost();
  await f.editor.fill("追问原来的回答");
  await f.send.click();
  const input = await post.received;
  assert.equal(input.reply_to, "history-reply");
  assert.match(f.page.url(), /message=history-reply$/);
  await f.page.getByText("追问原来的回答", { exact: true }).waitFor();
  post.reply({ id: "followup-receipt" });
  await f.page.waitForURL(origin + "/chat/thread-one");
  await f.page.getByText("追问原来的回答", { exact: true }).waitFor();
});

test("文本引用必须先确认，确认后才显示待发状态并提交原引用", async t => {
  const f = await fixture(t);
  const post = f.holdPost();
  await f.page.getByLabel("选择引用文本文件").setInputFiles({
    name: "引用.md", mimeType: "text/markdown", buffer: Buffer.from("合成的外部内容"),
  });
  await f.editor.fill("这是我的引用问题");
  await f.send.click();
  const confirm = f.page.getByRole("dialog", { name: "确认发送文本引用" });
  await confirm.waitFor();
  assert.equal(await f.page.getByText("正在发送…", { exact: true }).count(), 0);
  await confirm.getByRole("button", { name: "确认发送" }).click();
  const input = await post.received;
  assert.equal(input.mode, "text");
  assert.match(input.text, /这是我的引用问题/);
  assert.match(input.text, /合成的外部内容/);
  await f.page.getByText("正在发送…", { exact: true }).waitFor();
  post.reply({ id: "quoted-receipt" });
  await f.page.getByText("已提交", { exact: true }).waitFor();
  assert.equal(await f.editor.inputValue(), "");
});

test("相同文字按回执保留两条，回读先于第二次回执时不会产生第三条", async t => {
  const f = await fixture(t);
  const body = "用户主动再发送同一句";
  let lastKey;
  for (const id of ["first-message", "second-message"]) {
    const gate = f.holdPost();
    await f.editor.fill(body);
    await f.send.click();
    const accepted = await gate.received;
    assert.notEqual(accepted.key, lastKey);
    lastKey = accepted.key;
    f.canonical(accepted.cid, { id, text: body });
    const bubble = f.page.getByText(body, { exact: true });
    await f.page.waitForTimeout(3800);
    assert.equal(await bubble.count(), id === "first-message" ? 1 : 2);
    gate.reply({ id });
    await f.page.getByText("正在发送…", { exact: true }).waitFor({ state: "hidden" });
    assert.equal(await bubble.count(), id === "first-message" ? 1 : 2);
  }
});
