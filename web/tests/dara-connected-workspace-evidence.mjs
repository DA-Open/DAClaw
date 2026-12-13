import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { after, before, test } from "node:test";

const { chromium } = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url)("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5196";
const token = "synthetic-workspace-browser";
const project = { id: "p-evidence", name: "合成资料项目", pinned: false };
const conversation = { id: "c-evidence", title: "资料验收会话", kind: "project", pinned: false, project_id: project.id };
const ordinary = { id: "c-ordinary", title: "独立普通会话", kind: "ordinary", pinned: false };
const expires = "2031-04-01T08:00:00Z";
const binding = { id: "workspace_" + "a".repeat(32), project_id: project.id, device_id: "device-fixture",
  directory_id: "dir-fixture", alias: "研究资料", status: "active", generation: 2, expires_at: expires };
const other = { ...binding, id: "workspace_" + "b".repeat(32), alias: "等待确认目录", generation: 1, status: "pending" };
const skills = { items: [], workspace_management: 1, workspace_wait: 1, workspace_evidence: 1, workspace_pages: 1, workspace_multi_source: 1 };
const json = value => ({ json: value });
const path = "/conversations/" + conversation.id;
const waitId = "msg_" + "c".repeat(32);
let browser;

before(async () => { browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM }); });
after(async () => { await browser?.close(); });

async function browserFixture(t, respond, viewport = { width: 904, height: 881 }) {
  const ctx = await browser.newContext({ viewport, timezoneId: "Asia/Shanghai" });
  t.after(() => ctx.close());
  const page = await ctx.newPage();
  page.setDefaultTimeout(15000);
  await page.addInitScript(value => {
    if (!sessionStorage.getItem("evidence-started")) {
      sessionStorage.setItem("evidence-started", "yes");
      sessionStorage.setItem("daraos-harness-session", value);
    }
  }, token);
  await page.route("**/api/harness/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const pathname = url.pathname.replace(/^\/api\/harness/, "");
    if (pathname.startsWith("/device/") || pathname.startsWith("/auth/feishu/") && request.method() !== "GET") {
      assert.fail("The browser must not perform device or external write requests");
    }
    if (!pathname.startsWith("/auth/feishu/")) assert.equal(request.headers().authorization, "Bearer " + token);
    const explicit = await respond(pathname, request, url);
    if (explicit) return route.fulfill(explicit);
    const fixtures = {
      "/me/session": { account_id: "workspace-browser", login_method: "bearer" },
      "/me": { nickname: "资料验收账号", use_memory: false },
      "/conversations/dara": { id: "c-dara", title: "Dara", kind: "dara", pinned: false },
      "/conversations": { items: [conversation, ordinary] },
      [path]: conversation,
      ["/conversations/" + ordinary.id]: ordinary,
      "/projects": { items: [project] },
      ["/projects/" + project.id]: project,
      ["/projects/" + project.id + "/sources"]: { items: [] },
      ["/projects/" + project.id + "/workspaces"]: { items: [binding, other] },
      "/dialogue/skills": skills,
    };
    if (fixtures[pathname]) return route.fulfill(json(fixtures[pathname]));
    if (pathname.endsWith("/messages") || pathname.endsWith("/artifacts")) return route.fulfill(json({ items: [] }));
    return route.fulfill({ status: 404, json: {} });
  });
  return page;
}

test("project leave-a-question keeps the original row through a competing device submission", async t => {
  let wait;
  let question;
  let requestKey;
  let status = "waiting_local";
  let revision = 4;
  const sent = [];
  const waitPath = path + "/workspace-waits/" + waitId;
  const receipt = () => ({ message_id: waitId + ":user", reply_id: waitId + ":assistant",
    task_id: status === "submitted" ? "task-fixture" : null,
    events_url: status === "submitted" ? "/tasks/task-fixture/events" : null,
    workspace_wait: { id: waitId, status, expires_at: expires, alias: binding.alias, binding_id: binding.id },
  });
  const page = await browserFixture(t, (pathname, request, url) => {
    if (pathname === path + "/messages" && request.method() === "POST") {
      assert.deepEqual(request.postDataJSON(), { text: "请读本机资料", mode: "text", workspace_binding_id: binding.id });
      requestKey = request.headers()["idempotency-key"];
      assert.ok(requestKey);
      question = request.postDataJSON().text;
      wait = receipt();
      return { status: 202, json: wait };
    }
    if (pathname === path + "/messages" && request.method() === "GET") {
      const projection = receipt();
      const rows = question ? [
        { id: projection.message_id, position: 1, version: revision, kind: "user", mode: "text", text: question },
        { id: projection.reply_id, position: 1, version: revision, kind: "assistant", reply_to: projection.message_id,
          status: status === "submitted" ? "succeeded" : status, task_id: projection.task_id ?? undefined,
          workspace_wait: projection.workspace_wait,
          ...(status === "submitted" ? { text: "设备提交后的原会话答案", workspace_evidence: [
            { path: "研究/记录.md", file_sha256: "d".repeat(64), start_line: 4, end_line: 9 },
          ] } : {}) },
      ] : [];
      const timeline = { items: rows, after: "rev-" + revision };
      if (url.searchParams.has("around")) return json({ ...timeline, anchor_id: url.searchParams.get("around") });
      if (url.searchParams.get("after") === timeline.after) return json({ ...timeline, items: [] });
      return json(timeline);
    }
    if (pathname === waitPath) {
      sent.push(request.method());
      if (request.method() === "DELETE") {
        status = "submitted";
        revision++;
        return { status: 409, json: { message: "the local question already has a task" } };
      }
      return json(receipt());
    }
    if (pathname === "/conversations/" + ordinary.id + "/messages" && request.method() === "POST") {
      assert.equal(request.postDataJSON().text, "无关会话可继续");
      return { status: 202, json: { message_id: "ordinary-new:user", reply_id: "ordinary-new:assistant", task_id: "ordinary-task" } };
    }
  });
  await page.goto(origin + "/chat/" + conversation.id);
  await page.getByRole("button", { name: "本机目录留题" }).click();
  const modal = page.getByRole("dialog", { name: "为本机目录留题" });
  await modal.getByRole("radio", { name: /研究资料/ }).check();
  assert.equal(await modal.getByRole("radio", { name: /等待确认目录/ }).isDisabled(), true);
  await modal.getByText("在设备上直接发起读取").click();
  await modal.getByText(new RegExp("workspace ask-many.*" + conversation.id)).waitFor();
  await modal.getByRole("button", { name: "使用此目录" }).click();
  await page.getByRole("textbox", { name: "消息" }).fill("请读本机资料");
  await page.getByRole("button", { name: "发送" }).click();
  const progress = page.getByRole("region", { name: "本机留题进度" });
  await progress.getByText("等待设备确认").waitFor();
  assert.deepEqual([wait.task_id, wait.events_url], [null, null]);
  await progress.getByText("在原设备继续").click();
  await progress.getByText(new RegExp("resume-wait --wait " + waitId)).waitFor();
  await progress.getByRole("button", { name: "查询状态" }).click();
  await progress.getByRole("button", { name: "查询状态" }).waitFor();
  await page.goto(origin + "/chat/" + ordinary.id);
  await page.getByRole("textbox", { name: "消息" }).fill("无关会话可继续");
  await page.getByRole("button", { name: "发送" }).click();
  await page.goto(origin + "/chat/" + conversation.id);
  await progress.getByText("等待设备确认").waitFor();
  await progress.getByRole("button", { name: "取消留题" }).click();
  await page.getByText("设备提交后的原会话答案").waitFor();
  await progress.getByText("设备已提交到原会话").waitFor();
  await page.getByText("资料出处", { exact: true }).click();
  await page.getByText("第 4–9 行", { exact: false }).waitFor();
  assert.deepEqual(sent, ["GET", "DELETE", "GET"]);
  assert.equal(await page.getByText(question, { exact: true }).count(), 1);
});

test("mobile source cards preserve each authorized file and remove revoked evidence", async t => {
  let revoked = false;
  const multiId = "read-many:assistant";
  const singleId = "read-single:assistant";
  const revId = "revoked-wait:assistant";
  const source = (id, hash, ranges) => ({ snapshot_id: id, relative_path: "资料/同名.md",
    file_sha256: hash.repeat(64), total_bytes: 5050, page_ranges: ranges });
  const multi = { snapshot_id: "manifest", expires_at: expires, sources: [
    source("src-east", "a", [[0, 4096]]), source("src-west", "b", []),
  ] };
  const single = { ...source("src-legacy", "c", [[5, 64]]), relative_path: "旧版单份.md", expires_at: expires };
  const page = await browserFixture(t, (pathname, _request, url) => {
    if (pathname === path + "/messages") {
      const rows = [
        { id: multiId, position: 1, version: 1, kind: "assistant", status: revoked ? "unavailable" : "succeeded",
          ...(revoked ? {} : { text: "两份同名资料的核对结果", workspace_snapshot: multi }) },
        { id: singleId, position: 2, version: 1, kind: "assistant", status: "succeeded", text: "旧版单份读取", workspace_snapshot: single },
        { id: revId, position: 3, version: 1, kind: "assistant", status: "expired", workspace_wait: {
          id: "expired-wait", status: "expired", alias: binding.alias, expires_at: expires, binding_id: binding.id,
        } },
      ];
      const around = url.searchParams.get("around");
      if (around) return revoked && around === multiId ? { status: 404, json: { message: "不可访问" } } :
        json({ items: rows.filter(item => item.id === around), anchor_id: around, after: revoked ? "v2" : "v1" });
      return json({ items: url.searchParams.has("after") ? [] : rows, after: revoked ? "v2" : "v1" });
    }
  }, { width: 390, height: 844 });
  await page.goto(origin + "/chat/" + conversation.id);
  await page.getByText("留题已过期").waitFor();
  await page.getByText("资料出处 · 2 份").click();
  assert.equal(await page.getByText("资料/同名.md", { exact: true }).count(), 2);
  await page.getByText(/实际已读区间 \[0, 4096\)/).waitFor();
  await page.getByText(/暂无已读页记录/).waitFor();
  await page.getByText("资料出处 · 1 份").click();
  await page.getByText("旧版单份.md").waitFor();
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  assert.equal(overflow, false);
  revoked = true;
  await page.getByText("资料出处 · 2 份").waitFor({ state: "hidden" });
  assert.equal(await page.getByText("两份同名资料的核对结果", { exact: true }).count(), 0);
  assert.equal(await page.getByText("旧版单份.md").count(), 1);
});

test("unknown workspace capability versions leave ordinary project chat available", async t => {
  const sent = [];
  let lookup = 0;
  const page = await browserFixture(t, (pathname, request) => {
    if (pathname === "/dialogue/skills") return json({ items: [], workspace_wait: 2, workspace_pages: "1", workspace_evidence: 0 });
    if (pathname === "/projects/" + project.id + "/workspaces") lookup++;
    if (pathname === path + "/messages" && request.method() === "POST") {
      sent.push(request.postDataJSON());
      return { status: 202, json: { message_id: "older:user", reply_id: "older:assistant", task_id: "normal-task" } };
    }
  });
  await page.goto(origin + "/chat/" + conversation.id);
  await page.getByRole("textbox", { name: "消息" }).fill("旧版仍可正常聊天");
  const response = page.waitForResponse(result => result.request().method() === "POST" &&
    new URL(result.url()).pathname.endsWith(path + "/messages"));
  await page.getByRole("button", { name: "发送" }).click();
  assert.equal((await response).status(), 202);
  assert.equal(await page.getByRole("button", { name: /本机目录留题|本机资料使用方法/ }).count(), 0);
  assert.equal(lookup, 0);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].text, "旧版仍可正常聊天");
  assert.equal("workspace_binding_id" in sent[0], false);
});

test("a new project draft can select one directory before the conversation exists", async t => {
  const order = [];
  let submitted;
  const page = await browserFixture(t, (pathname, request) => {
    if (pathname === "/conversations" && request.method() === "POST") {
      order.push("create");
      assert.deepEqual(request.postDataJSON(), { title: "新建项目会话留题", project_id: project.id });
      return { status: 201, json: conversation };
    }
    if (pathname === path + "/messages" && request.method() === "POST") {
      order.push("leave");
      submitted = request.postDataJSON();
      return { status: 202, json: { message_id: waitId + ":user", reply_id: waitId + ":assistant",
        task_id: null, events_url: null, workspace_wait: {
          id: waitId, status: "waiting_local", binding_id: binding.id, alias: binding.alias, expires_at: expires,
        } } };
    }
  });
  await page.goto(origin + "/");
  await page.getByRole("button", { name: project.name, exact: true }).click();
  await page.getByRole("button", { name: "本机目录留题" }).click();
  const modal = page.getByRole("dialog", { name: "为本机目录留题" });
  await modal.getByText(/先在项目中发送一条消息并打开会话/).waitFor();
  await modal.getByRole("radio", { name: /研究资料/ }).check();
  await modal.getByRole("button", { name: "使用此目录" }).click();
  assert.equal(await page.getByRole("button", { name: "添加附件" }).isDisabled(), true);
  await page.getByRole("textbox", { name: "消息" }).fill("新建项目会话留题");
  const response = page.waitForResponse(result => result.request().method() === "POST" &&
    new URL(result.url()).pathname.endsWith(path + "/messages"));
  await page.getByRole("button", { name: "发送" }).click();
  assert.equal((await response).status(), 202);
  assert.deepEqual(order, ["create", "leave"]);
  assert.deepEqual(submitted, { text: "新建项目会话留题", mode: "text", workspace_binding_id: binding.id });
});
