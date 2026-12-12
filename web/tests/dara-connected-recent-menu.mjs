import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";
import process from "node:process";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const screenshotDir = process.env.DARA_RECENT_EVIDENCE;
const token = "recent-browser-fixture";
const dara = { id: "permanent", title: "Dara", kind: "dara", pinned: false };
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (screenshotDir) await mkdir(screenshotDir, { recursive: true });
});
after(async () => { await browser?.close(); });

async function context(t, viewport, { noProjects = false } = {}) {
  const store = {
    row: { id: "first", title: "验收合成对话", kind: "ordinary", pinned: false, unread: false },
    archived: false, moved: false, blockMove: false, deletes: 0, unreadWrites: [], exports: 0,
    projects: noProjects ? [] : [{ id: "project-one", name: "验收项目一", pinned: false }],
  };
  const context = await browser.newContext({ viewport });
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  await page.addInitScript(value => {
    if (location.pathname === "/") sessionStorage.setItem("daraos-harness-session", value);
  }, token);
  await context.route("**/api/harness/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace("/api/harness", "");
    if (path === "/auth/feishu/session") return route.fulfill({ json: { enabled: false, remembered: false } });
    assert.equal(request.headers().authorization, "Bearer " + token);
    const method = request.method();
    const body = () => request.postDataJSON();
    if (path === "/conversations/first/export") {
      assert.equal(method, "GET");
      store.exports++;
      return route.fulfill({ contentType: "text/markdown; charset=utf-8", body: "# 合成对话\n\n合成结论。\n" });
    }
    if (path === "/projects" && method === "POST") {
      const project = { id: "created-project", name: body().name, pinned: false };
      store.projects.push(project);
      return route.fulfill({ status: 201, json: project });
    }
    if (path === "/conversations/first" && method === "PATCH") {
      if ("archived" in body()) store.archived = body().archived;
      else store.row.title = body().title;
    }
    if (path === "/conversations/first" && method === "DELETE") store.deletes++;
    if (path === "/conversations/first/pin") store.row.pinned = body().pinned;
    if (path === "/conversations/first/unread") {
      store.row.unread = body().unread;
      store.unreadWrites.push(body().unread);
    }
    if (path === "/conversations/first/project") {
      if (store.blockMove) return route.fulfill({ status: 409, json: { message: "会话使用了项目数据，不能移动。" } });
      store.row.project_id = body().project_id;
      store.moved = true;
    }
    const project = url.searchParams.get("project_id");
    const records = {
      "/me/session": { account_id: "recent-browser" },
      "/me": { nickname: "验收身份" },
      "/conversations": { items: !store.deletes && (!project || project === store.row.project_id) &&
        store.archived === (url.searchParams.get("archived") === "true") ? [store.row] : [] },
      "/conversations/dara": dara,
      "/conversations/first": !store.deletes || method === "DELETE" ? store.row : undefined,
      "/conversations/first/pin": store.row,
      "/conversations/first/unread": store.row,
      "/conversations/first/project": store.row,
      "/conversations/first/messages": { items: [] },
      "/projects": { items: store.projects },
      "/dialogue/skills": { items: [] },
    };
    await route.fulfill(records[path] ? { json: records[path] } : { status: 404 });
  });
  await page.goto(origin);
  return { page, store, context };
}

async function screenshot(page, name) {
  if (screenshotDir) await page.screenshot({ path: screenshotDir + "/" + name + ".png", animations: "disabled" });
}

test("desktop menu is anchored and mutates real API contracts for title, pin, unread and projects", async t => {
  const { page, store } = await context(t, { width: 904, height: 881 });
  const sidebar = page.getByRole("navigation", { name: "最近对话" });
  const trigger = () => sidebar.getByRole("button", { name: store.row.title + " 对话操作" });
  const menu = page.getByRole("menu", { name: "对话操作" });
  await trigger().focus();
  await page.keyboard.press("ArrowDown");
  await menu.getByRole("menuitem", { name: "重命名", exact: true }).waitFor();
  const rect = await menu.boundingBox();
  const anchor = await trigger().boundingBox();
  assert.ok(rect.x >= anchor.x + anchor.width && rect.x < anchor.x + anchor.width + 10);
  assert.ok(Math.abs(rect.y - anchor.y) < 3);
  assert.equal(await page.getByRole("dialog").count(), 0);
  assert.equal(await menu.getByRole("menuitem").count(), 9);
  assert.equal(await menu.getByText("分区", { exact: true }).count(), 0);
  await screenshot(page, "recent-menu-904");
  await page.keyboard.press("R");
  const rename = page.getByRole("dialog", { name: "重命名对话" });
  await rename.getByRole("textbox", { name: "对话名称" }).fill("验收新名称");
  await rename.getByRole("button", { name: "保存" }).click();
  await sidebar.getByRole("link", { name: "验收新名称" }).waitFor();
  assert.equal(store.row.title, "验收新名称");

  await trigger().click();
  await page.keyboard.press("P");
  await sidebar.getByRole("link", { name: /验收新名称.*置顶/ }).waitFor();
  await menu.waitFor({ state: "hidden" });
  assert.equal(store.row.pinned, true);
  await trigger().click();
  await page.keyboard.press("U");
  await sidebar.getByRole("img", { name: "未读" }).waitFor();
  await menu.waitFor({ state: "hidden" });
  await page.reload();
  await sidebar.getByRole("img", { name: "未读" }).waitFor();
  assert.deepEqual(store.unreadWrites, [true]);
  await sidebar.getByRole("link", { name: /验收新名称.*置顶/ }).click();
  await sidebar.getByRole("img", { name: "未读" }).waitFor({ state: "hidden" });
  assert.deepEqual(store.unreadWrites, [true, false]);

  await trigger().click();
  await page.keyboard.press("U");
  await sidebar.getByRole("img", { name: "未读" }).waitFor();
  await menu.waitFor({ state: "hidden" });
  assert.deepEqual(store.unreadWrites, [true, false, true]);
  await trigger().click();
  const project = menu.getByRole("menuitem", { name: "项目", exact: true });
  await project.focus();
  await page.keyboard.press("ArrowRight");
  const submenu = page.getByRole("menu", { name: "移动到项目" });
  const option = submenu.getByRole("menuitem", { name: "验收项目一" });
  store.blockMove = true;
  await option.click();
  await submenu.getByRole("alert").getByText("会话使用了项目数据，不能移动。").waitFor();
  store.blockMove = false;
  await option.click();
  await submenu.waitFor({ state: "hidden" });
  assert.equal(store.row.project_id, "project-one");
  assert.equal(store.moved, true);
});

test("mobile dark menu stays inside the viewport, restores focus, and confirms destructive operations", async t => {
  const { page, store } = await context(t, { width: 390, height: 670 });
  await page.getByRole("button", { name: "切换深色", exact: true }).click();
  await page.getByRole("button", { name: "打开侧栏" }).click();
  const trigger = page.getByRole("button", { name: "验收合成对话 对话操作" });
  const menu = page.getByRole("menu", { name: "对话操作" });
  await trigger.click();
  await menu.waitFor();
  const bounds = await menu.boundingBox();
  const anchor = await trigger.boundingBox();
  assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= 390);
  assert.ok(bounds.y >= 0 && bounds.y + bounds.height <= 670);
  assert.ok(bounds.y >= anchor.y + anchor.height || bounds.y + bounds.height <= anchor.y);
  const archive = menu.getByRole("menuitem", { name: "归档", exact: true });
  assert.equal(await archive.getAttribute("aria-keyshortcuts"), "A");
  await screenshot(page, "recent-menu-dark-390");
  await menu.getByRole("menuitem", { name: "分享" }).click();
  const sharing = page.getByRole("menu", { name: "分享对话" });
  await sharing.getByRole("menuitem", { name: "导出最近 25 条消息 Markdown" }).waitFor();
  await screenshot(page, "recent-share-dark-390");
  await page.keyboard.press("Escape");
  await menu.waitFor();
  assert.equal(await menu.getByRole("menuitem", { name: "分享" }).evaluate(node => document.activeElement === node), true);
  await page.keyboard.press("Escape");
  assert.equal(await trigger.evaluate(node => document.activeElement === node), true);
  await trigger.click();
  await page.keyboard.press("A");
  await trigger.waitFor({ state: "hidden" });
  assert.equal(store.archived, true);
  await page.getByRole("button", { name: "验收身份的个人设置" }).click();
  const settings = page.getByRole("dialog", { name: "设置" });
  await settings.getByRole("button", { name: "已归档对话", exact: true }).click();
  await settings.getByRole("button", { name: "恢复对话：验收合成对话" }).click();
  await settings.getByText("暂无已归档对话。").waitFor();
  assert.equal(store.archived, false);
  await settings.getByRole("button", { name: "关闭弹窗" }).click();
  await page.getByRole("button", { name: "打开侧栏" }).click();
  await trigger.click();
  await menu.getByRole("menuitem", { name: "永久删除" }).click();
  const confirm = page.getByRole("dialog", { name: "永久删除对话" });
  await confirm.getByRole("button", { name: "取消" }).click();
  assert.equal(store.deletes, 0);
  await page.getByRole("button", { name: "打开侧栏" }).click();
  await trigger.click();
  await menu.getByRole("menuitem", { name: "永久删除" }).click();
  await confirm.getByRole("button", { name: "永久删除" }).click();
  await confirm.waitFor({ state: "hidden" });
  assert.equal(store.deletes, 1);
});

test("share downloads Markdown locally, private copy keeps the link private, and opening a window retains authorization", async t => {
  const { page, store, context: browserContext } = await context(t, { width: 904, height: 881 });
  await browserContext.grantPermissions(["clipboard-read", "clipboard-write"], { origin });
  const trigger = page.getByRole("button", { name: "验收合成对话 对话操作" });
  const menu = page.getByRole("menu", { name: "对话操作" });
  await trigger.click();
  await menu.getByRole("menuitem", { name: "分享" }).click();
  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("menuitem", { name: "导出最近 25 条消息 Markdown" }).click();
  const download = await downloadPromise;
  assert.equal(download.suggestedFilename(), "合成对话－最近25条消息.md");
  assert.equal(store.exports, 1);
  await page.getByRole("menu").waitFor({ state: "hidden" });
  await trigger.click();
  await menu.getByRole("menuitem", { name: "复制" }).click();
  await page.getByRole("menuitem", { name: "复制私有链接" }).click();
  await page.getByRole("menu").waitFor({ state: "hidden" });
  assert.equal(await page.evaluate(() => navigator.clipboard.readText()), origin + "/chat/first");
  assert.equal(store.exports, 1);
  await trigger.click();
  const popupPromise = page.waitForEvent("popup");
  await page.keyboard.press("W");
  const popup = await popupPromise;
  await popup.waitForURL(origin + "/chat/first");
  await popup.getByRole("button", { name: "搜索对话" }).waitFor();
  assert.equal(await popup.evaluate(() => window.opener === null), true);
});

test("an account without projects can open the project submenu and use the existing creation form", async t => {
  const { page, store } = await context(t, { width: 904, height: 881 }, { noProjects: true });
  await page.getByRole("button", { name: "验收合成对话 对话操作" }).click();
  await page.getByRole("menuitem", { name: "项目", exact: true }).click();
  const submenu = page.getByRole("menu", { name: "移动到项目" });
  await submenu.getByText("暂无可移动到的项目。").waitFor();
  await submenu.getByRole("menuitem", { name: "新建项目", exact: true }).click();
  await submenu.waitFor({ state: "hidden" });
  const editor = page.getByRole("dialog", { name: "新建项目" });
  await editor.getByRole("textbox", { name: "项目名称" }).fill("新建的合成项目");
  await editor.getByRole("button", { name: "创建", exact: true }).click();
  await page.getByRole("button", { name: "新建的合成项目", exact: true }).waitFor();
  assert.equal(store.projects[0].name, "新建的合成项目");
  assert.equal(store.moved, false);
});
