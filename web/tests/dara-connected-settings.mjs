import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";
import process from "node:process";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const evidence = process.env.DARA_SETTINGS_EVIDENCE;
const token = "settings-browser-fixture";
const dara = { id: "dara", title: "Dara", kind: "dara", pinned: false };
const archivedFirst = { id: "one", title: "验收归档对话一", kind: "ordinary", pinned: false };
const archivedSecond = { id: "two", title: "验收归档对话二", kind: "ordinary", pinned: false };
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(async () => { await browser?.close(); });

async function context(t, viewport, handle) {
  const context = await browser.newContext({ viewport });
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(9000);
  await page.addInitScript(value => sessionStorage.setItem("daraos-harness-session", value), token);
  await page.route("**/api/harness/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace("/api/harness", "");
    if (path === "/auth/feishu/session") {
      assert.equal(request.headers().authorization, undefined);
      await route.fulfill({ json: { enabled: true, remembered: false } });
      return;
    }
    assert.equal(request.headers().authorization, "Bearer " + token);
    const custom = handle(path, url, request);
    const base = {
      "/me/session": { account_id: "settings-browser", login_method: "bearer" },
      "/me": { nickname: "验收身份", use_memory: true },
      "/conversations": { items: [] },
      "/conversations/dara": dara,
      "/projects": { items: [{ id: "test-project", name: "验收项目", pinned: false }] },
      "/dialogue/skills": { items: [] },
    };
    const json = custom ?? base[path];
    await route.fulfill(json ? { json } : { status: 404 });
  });
  return page;
}

async function screenshot(page, name) {
  if (evidence) await page.screenshot({ path: evidence + "/" + name + ".png", animations: "disabled" });
}

test("checking the website is manual, keeps the loaded build, and can defer or refresh", async t => {
  const page = await context(t, { width: 904, height: 881 }, () => undefined);
  const artifactCommit = process.env.DARA_SETTINGS_REAL_COMMIT;
  const artifactVersion = process.env.DARA_SETTINGS_REAL_VERSION ?? "0.2.4";
  const commit = artifactCommit ?? "a".repeat(40);
  let status = 200;
  let version = artifactVersion;
  let siteCommit = commit;
  let stampReads = 0;
  await page.route("**/assets/dara-release.json", route => {
    assert.equal(route.request().headers().authorization, undefined);
    stampReads += 1;
    return route.fulfill({ status, json: { version, commit: siteCommit, api_compat: "harness-v1", pg_schema: "0028" } });
  });
  await page.goto(origin);
  await page.getByRole("button", { name: "验收身份的个人设置" }).click();
  const settings = page.getByRole("dialog", { name: "设置" });
  await settings.getByRole("button", { name: "版本", exact: true }).click();
  const check = settings.getByRole("button", { name: "检查更新" });
  await check.waitFor();
  assert.equal(stampReads, 0);
  assert.equal(await settings.getByRole("button", { name: "一键更新" }).count(), 0);
  await check.click();
  if (!artifactCommit) {
    await settings.getByText("未记录", { exact: true }).waitFor();
    await settings.getByText(/当前页面未记录构建版本/).waitFor();
    assert.equal(await settings.getByRole("button", { name: "刷新加载" }).count(), 0);
    assert.equal(stampReads, 1);
    return;
  }
  await settings.getByText("已加载站点当前版本").waitFor();
  assert.equal(await settings.getByText(commit.slice(0, 12), { exact: true }).getAttribute("title"), commit);
  assert.equal(await settings.getByText("harness-v1", { exact: true }).count(), 1);

  version = "9.8.7";
  siteCommit = "c".repeat(40);
  await check.click();
  await settings.getByText("站点现可加载版本 9.8.7").waitFor();
  await settings.getByText(artifactVersion, { exact: true }).waitFor();
  await screenshot(page, "ui-release-version");
  await settings.getByRole("button", { name: "暂不更新" }).click();
  await settings.getByText("已暂缓刷新").waitFor();
  assert.equal(await settings.getByRole("button", { name: "刷新加载" }).count(), 0);
  status = 503;
  await check.click();
  await settings.getByText("无法读取站点版本，可以重试").waitFor();
  status = 200;
  await check.click();
  await Promise.all([
    page.waitForEvent("framenavigated", frame => frame === page.mainFrame()),
    settings.getByRole("button", { name: "刷新加载" }).click(),
  ]);
  assert.equal(stampReads, 4);
});

test("a paired browser points to desktop settings and has no install action", async t => {
  const page = await context(t, { width: 904, height: 881 }, path => path === "/me/browser-session"
    ? { available: true, remembered: true, pairing_admin: false } : undefined);
  await page.goto(origin);
  await page.getByRole("button", { name: "验收身份的个人设置" }).click();
  const settings = page.getByRole("dialog", { name: "设置" });
  await settings.getByRole("button", { name: "版本", exact: true }).click();
  await settings.getByText(/升级应用请回到桌面/).waitFor();
  assert.equal(await settings.getByRole("button", { name: "一键更新" }).count(), 0);
});

test("Mac trial shows manual replacement and never offers the Windows updater", async t => {
  const page = await context(t, { width: 904, height: 881 }, () => undefined);
  await page.addInitScript(() => {
    window.daraDesktop = {
      macOS: true, credentialIsolation: false,
      capabilities: async () => ({ remember: false, notifications: false }),
      updates: {
        watch: () => () => {},
        status: async () => ({ status: "unconfigured", currentVersion: "0.2.6" }),
      },
    };
  });
  await page.goto(origin);
  await page.getByRole("button", { name: "验收身份的个人设置" }).click();
  const settings = page.getByRole("dialog", { name: "设置" });
  await settings.getByRole("button", { name: "版本", exact: true }).click();
  await settings.getByText(/Mac 试用版需手动替换应用/).waitFor();
  assert.equal(await settings.getByRole("button", { name: /检查更新|一键更新/ }).count(), 0);
});

test("desktop shows inline check, defer, confirmation, progress and recoverable failure", async t => {
  const page = await context(t, { width: 904, height: 881 }, () => undefined);
  await page.addInitScript(() => {
    let state = { status: "configured", currentVersion: "0.2.4" };
    let watcher;
    const history = [];
    const set = (status, rest = {}) => {
      state = { status, currentVersion: "0.2.4", ...rest };
      watcher?.(state);
      return state;
    };
    window.qaUpdates = { history, empty: true, finish: null };
    window.daraDesktop = {
      credentialIsolation: false,
      capabilities: async () => ({ remember: false, notifications: false }),
      updates: {
        watch(listener) { watcher = listener; return () => { watcher = null; }; },
        status: async () => state,
        async check() {
          history.push("check");
          return window.qaUpdates.empty ? set("empty") :
            set("available", { version: "0.2.5", notes: "<b>试验发布说明</b>\n第二行" });
        },
        async install() {
          history.push("install");
          set("downloading", { version: "0.2.5" });
          await new Promise(resolve => { window.qaUpdates.finish = resolve; });
          return set("integrity");
        },
        async dismiss() { history.push("dismiss"); return set("deferred"); },
      },
    };
  });
  let metadataRequests = 0;
  await page.route("**/assets/dara-release.json", route => {
    metadataRequests++;
    return route.fulfill({ status: 500 });
  });
  const effects = () => page.evaluate(() => window.qaUpdates.history);
  await page.goto(origin);
  await page.getByRole("button", { name: "验收身份的个人设置" }).click();
  const settings = page.getByRole("dialog", { name: "设置" });
  await settings.getByRole("button", { name: "版本", exact: true }).click();
  await settings.getByText("尚未检查更新").waitFor();
  assert.deepEqual(await effects(), []);
  const check = settings.getByRole("button", { name: "检查更新" });
  await check.click();
  await settings.getByText("发布渠道尚无正式版本").waitFor();
  await page.evaluate(() => { window.qaUpdates.empty = false; });
  await check.click();
  await settings.getByText("可用版本 0.2.5").waitFor();
  await settings.getByText(/<b>试验发布说明<\/b>/).waitFor();
  await screenshot(page, "desktop-release-offer");
  await settings.getByRole("button", { name: "暂不更新" }).click();
  await settings.getByText("已暂缓更新").waitFor();
  assert.deepEqual(await effects(), ["check", "check", "dismiss"]);
  await check.click();
  await settings.getByRole("button", { name: "一键更新" }).click();
  await settings.getByText("正在下载并核验安装包…").waitFor();
  assert.equal(await check.isDisabled(), true);
  assert.equal(await settings.getByRole("button", { name: "一键更新" }).count(), 0);
  await page.evaluate(() => window.qaUpdates.finish());
  await settings.getByText("安装包长度或摘要不符").waitFor();
  await check.click();
  await settings.getByText("可用版本 0.2.5").waitFor();
  assert.deepEqual(await effects(), ["check", "check", "dismiss", "check", "install", "check"]);
  assert.equal(metadataRequests, 0);
});

test("personal account identifies the authentication method and explains disabled webpage and bot access", async t => {
  const reason = "此账号尚未开通网页关注。可将个人信息中的账号标识发给管理员申请开通。";
  const robotReason = "此账号尚未开通机器人管理。可将个人信息中的账号标识发给管理员申请开通。";
  const page = await context(t, {width:904,height:881}, path => {
    if (path === "/me/web-watches") return {items: [], can_schedule: false, unavailable_reason: reason, allowed_intervals: [15,60]};
    if (path === "/me/feishu/bots") return {items: [], enabled: false, selected_id: null, unavailable_reason: robotReason};
    if (path === "/suggestions") return [];
    if (path === "/me/watches") return {items: []};
  });
  await page.goto(origin);
  const sidebar = page.getByRole("complementary", {name:"聊天侧栏"});
  await sidebar.getByRole("link", {name:"定时任务",exact:true}).click();
  await page.getByRole("link", {name:"管理数据与网页关注",exact:true}).click();
  await page.getByText(reason).waitFor();
  assert.equal(await page.getByRole("button", {name:"添加网页",exact:true}).isDisabled(), true);
  await sidebar.getByRole("button", {name:"验收身份的个人设置"}).click();
  await page.getByText("访问令牌",{exact:true}).waitFor();
  await page.getByRole("button", {name:"复制账号标识"}).waitFor();
  await page.getByRole("button", {name:"飞书",exact:true}).click();
  await page.getByText(robotReason).waitFor();
  assert.equal(await page.getByRole("button", {name:"添加机器人"}).count(), 0);
});

test("focus sidebar opens scheduled webpages and preserves their changes and account settings", async t => {
  let watch;
  const cadence = [15, 60, 360, 1440];
  const change = { id: "update", title: "公告已更新", summary: "新增招聘通知", created_at: "2026-12-10T12:00:00Z", delivery_status: "sent" };
  const page = await context(t, { width: 904, height: 881 }, (path, url, request) => {
    if (path === "/me/web-watches" && request.method() === "GET") return { items: watch ? [watch] : [], allowed_intervals: cadence, can_schedule: true };
    if (path === "/me/web-watches" && request.method() === "POST") {
      const payload = request.postDataJSON();
      assert.deepEqual(payload, { name: "实验室公告", interval_minutes: 360, url: "https://example.org/news" });
      watch = { id: "web-rule", ...payload, paused: false, last_status: "pending", last_error: null,
        next_check_at: "2026-12-10T12:00:00Z", last_checked_at: null, last_changed_at: null, latest_change: null };
      return watch;
    }
    if (path === "/me/web-watches/web-rule" && request.method() === "PATCH") return watch = {...watch, ...request.postDataJSON()};
    if (path === "/me/web-watches/web-rule" && request.method() === "DELETE") { watch = undefined; return {deleted: true}; }
    if (path === "/me/web-watches/history") { assert.equal(url.searchParams.get("watch_id"),"web-rule"); return {items:[change]}; }
    if (path === "/suggestions") return [];
    if (path === "/me/watches" || path === "/memories") return {items:[]};
  });
  await page.goto(origin);
  const sidebar = page.getByRole("complementary", {name:"聊天侧栏"});
  await sidebar.getByRole("link", {name:"定时任务",exact:true}).click();
  await page.getByRole("link", {name:"管理数据与网页关注",exact:true}).click();
  await page.getByRole("heading", {name:"Dara 的关注建议"}).waitFor();
  await page.getByText("还没有关注的网页。").waitFor();
  await page.getByRole("button", {name:"添加网页",exact:true}).click();
  const add = page.getByRole("dialog", {name:"添加网页关注"});
  await add.getByLabel("名称").fill("实验室公告");
  await add.getByLabel("网页地址").fill("https://example.org/news");
  await add.getByLabel("检查频率").selectOption("360");
  await add.getByRole("button", {name:"开始关注"}).click();
  const rule = page.getByRole("article", {name:"实验室公告"});
  await rule.getByText("等待首次检查").waitFor();
  await rule.getByRole("button", {name:"暂停"}).click();
  await rule.getByText("已暂停").waitFor();
  await rule.getByRole("button", {name:"恢复"}).click();
  await rule.getByText("每 6 小时").waitFor();
  await rule.getByRole("button", {name:"编辑"}).click();
  const edit = page.getByRole("dialog", {name:"编辑网页关注"});
  await edit.getByLabel("检查频率").selectOption("60");
  await edit.getByRole("button", {name:"保存修改"}).click();
  await rule.getByText("每小时").waitFor();
  await rule.getByRole("button", {name:"变化记录"}).click();
  await page.getByText(change.summary).waitFor();
  await page.getByRole("button", {name:"关闭弹窗"}).click();
  await page.getByRole("button", {name:"收起侧栏"}).click();
  await page.getByRole("navigation", {name:"收起的侧栏"}).getByRole("button", {name:"定时任务",exact:true}).click();
  await page.setViewportSize({width:390,height:844});
  await page.getByRole("button", {name:"打开侧栏"}).click();
  await sidebar.getByRole("link", {name:"定时任务",exact:true}).click();
  await page.getByRole("link", {name:"管理数据与网页关注",exact:true}).click();
  assert.equal(await page.getByRole("main").evaluate(el => el.scrollWidth <= el.clientWidth), true);
  await screenshot(page, "focus-mobile");
  await rule.getByRole("button", {name:"删除"}).click();
  await page.getByRole("button", {name:"确认删除"}).click();
  await page.getByText("还没有关注的网页。").waitFor();
});

test("desktop sidebar aligns its section headings and settings restores archived conversations across pages", async t => {
  const restored = new Set();
  const cursors = new Set();
  const page = await context(t, { width: 904, height: 881 }, (path, url, request) => {
    if (path === "/conversations" && url.searchParams.get("archived") === "true") {
      const cursor = url.searchParams.get("before");
      cursors.add(cursor);
      assert.equal(url.searchParams.get("limit"), "20");
      if (restored.size === 2) return { items: [] };
      const row = cursor ? archivedSecond : archivedFirst;
      return { items: restored.has(row.id) ? [] : [row], before: cursor ? null : "page-2" };
    }
    if (path === "/conversations") return {
      items: [archivedFirst, archivedSecond].filter(row => restored.has(row.id)),
    };
    if (path === "/me/memory") return {
      confirmed: [{ id: "saved", summary: "验收：先给结论", text: "结论先说，需要时给具体依据。", source: "manual",
                    status: "confirmed", updated_at: "2026-12-09T08:00:00Z" }],
      candidates: [{ id: "pending", summary: "验收：同类条目放在一起", text: "用列表把同类条目分组。", source: "inferred", status: "candidate" }],
    };
    if (request.method() === "PATCH" && path.startsWith("/conversations/")) {
      assert.deepEqual(request.postDataJSON(), { archived: false });
      const id = path.split("/").at(-1);
      restored.add(id);
      return { id };
    }
  });
  await page.goto(origin);
  const sidebar = page.getByRole("complementary", { name: "聊天侧栏" });
  const project = sidebar.getByRole("heading", { name: "项目", level: 2, exact: true });
  const recent = sidebar.getByRole("heading", { name: "最近对话", level: 2, exact: true });
  const add = sidebar.getByRole("button", { name: "新建项目", exact: true });
  const geometry = await Promise.all([project, recent, add].map(locator => locator.evaluate(el => {
    const rect = el.getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(el);
    const text = range.getBoundingClientRect();
    return { textLeft: text.left, centerY: rect.y + rect.height / 2, weight: getComputedStyle(el).fontWeight };
  })));
  assert.ok(Math.abs(geometry[0].textLeft - geometry[1].textLeft) < 1);
  assert.ok(Math.abs(geometry[0].centerY - geometry[2].centerY) < 1);
  assert.equal(geometry[0].weight, geometry[1].weight);
  assert.equal(await sidebar.getByRole("button", { name: "更多", exact: true }).count(), 0);
  await screenshot(page, "sidebar-904");

  await sidebar.getByRole("button", { name: "验收身份的个人设置" }).click();
  const settings = page.getByRole("dialog", { name: "设置" });
  await settings.getByRole("button", { name: "已归档对话", exact: true }).click();
  await settings.getByText(archivedFirst.title).waitFor();
  await settings.getByRole("button", { name: "加载更多" }).click();
  await settings.getByText(archivedSecond.title).waitFor();
  assert.deepEqual([...cursors], [null, "page-2"]);
  await settings.locator("button:not(:disabled)").filter({ hasText: "刷新归档列表" }).waitFor();
  await screenshot(page, "archive-904-light");
  await settings.getByRole("button", { name: "恢复对话：" + archivedSecond.title }).click();
  await settings.getByText(archivedSecond.title).waitFor({ state: "hidden" });
  await settings.getByRole("button", { name: "恢复对话：" + archivedFirst.title }).click();
  await settings.getByText("暂无已归档对话。").waitFor();
  await settings.getByRole("button", { name: "记忆", exact: true }).click();
  await settings.getByRole("button", { name: "打开记忆摘要" }).click();
  const summary = page.getByRole("dialog", { name: "记忆摘要" });
  await summary.getByText("结论先说，需要时给具体依据。").waitFor();
  const edges = await summary.evaluate(dialog => {
    const header = dialog.querySelector("header").getBoundingClientRect();
    const content = dialog.querySelector(".dara-memory-content").getBoundingClientRect();
    const actions = dialog.querySelector(".dara-settings-row-controls").getBoundingClientRect();
    const date = dialog.querySelector(".dara-memory-updated time");
    const range = document.createRange();
    range.selectNodeContents(date);
    return { contentWidth: content.width, headerRight: header.right, contentRight: content.right,
      actionsRight: actions.right, dateLines: range.getClientRects().length };
  });
  assert.ok(edges.contentWidth > 570);
  assert.ok(Math.abs(edges.headerRight - edges.contentRight) < 1);
  assert.ok(Math.abs(edges.headerRight - edges.actionsRight) < 1);
  assert.equal(edges.dateLines, 1);
  await screenshot(page, "memory-904-light");
  await summary.getByRole("button", { name: "关闭弹窗" }).click();
  await settings.getByRole("button", { name: "关闭弹窗" }).click();
  await sidebar.getByRole("link", { name: archivedFirst.title }).waitFor();
  await sidebar.getByRole("link", { name: archivedSecond.title }).waitFor();
  await page.getByRole("button", { name: "收起侧栏" }).click();
  const rail = page.getByRole("navigation", { name: "收起的侧栏" });
  await rail.getByRole("button", { name: "技能列表" }).click();
  await page.getByRole("dialog", { name: "技能列表" }).waitFor();
});

test("mobile dark memory summary edits confirmed and pending records independently", async t => {
  let enabled = true;
  const stamp = "2026-12-09T08:00:00Z";
  const confirmed = {
    id: "saved", summary: "验收：回答先给结论", source: "manual", status: "confirmed", updated_at: stamp,
    text: "合成测试旧记录正文无需二次点击阅读。".repeat(30) + "末尾仍然可读。",
  };
  let candidate = {
    id: "candidate", summary: "验收：使用短句", source: "inferred", status: "candidate", updated_at: stamp,
    observations: [{ origin: "current", text: "这条更新也改成简洁说明" },
                   { origin: "earlier", text: "那段解释请改成简洁说明" }],
  };
  const promoted = [];
  let pendingText = "用短句表达";
  const page = await context(t, { width: 390, height: 844 }, (path, url, request) => {
    if (path === "/me") {
      if (request.method() === "PATCH") enabled = request.postDataJSON().use_memory;
      return { nickname: "验收身份", use_memory: enabled };
    }
    if (path === "/me/memory") {
      assert.equal(url.searchParams.get("include_text"), "true");
      return { confirmed: [confirmed, ...promoted], candidates: candidate ? [{ ...candidate, text: pendingText }] : [] };
    }
    if (path === "/memories/saved") return { text: confirmed.text, record: { tags: ["fixture"] } };
    if (path === "/memories/saved/revise") {
      const data = request.postDataJSON();
      assert.deepEqual(data.tags, ["fixture"]);
      assert.equal(data.text, "验收：回答附上依据的正文");
      confirmed.summary = data.summary;
      confirmed.text = data.text;
      return { ok: true };
    }
    if (path === "/memories/candidate") return { text: pendingText, record: { tags: ["candidate"] } };
    if (path === "/memories/candidate/revise") {
      const data = request.postDataJSON();
      assert.deepEqual(data.tags, ["candidate"]);
      candidate = { ...candidate, id: "revised", summary: data.summary };
      pendingText = data.text;
      return candidate;
    }
    if (path === "/memories/revised/confirm") {
      assert.equal(pendingText, "每行只说明一个行动");
      promoted.push({ ...candidate, status: "confirmed", text: pendingText });
      candidate = undefined;
      return promoted[0];
    }
  });
  await page.goto(origin);
  await page.getByRole("button", { name: "切换深色" }).click();
  await page.getByRole("button", { name: "切换浅色" }).waitFor();
  await page.goto(origin + "/settings");
  const settings = page.getByRole("dialog", { name: "设置" });
  await settings.getByRole("button", { name: "记忆", exact: true }).click();
  const memory = settings.getByRole("switch", { name: "启用记忆" });
  assert.equal(await memory.getAttribute("aria-checked"), "true");
  await memory.click();
  await settings.getByRole("switch", { name: "启用记忆", checked: false }).waitFor();
  assert.equal(enabled, false);
  await settings.getByRole("button", { name: "打开记忆摘要" }).click();
  const summary = page.getByRole("dialog", { name: "记忆摘要" });
  const pending = summary.getByRole("region", { name: "待确认的记忆" });
  const active = summary.getByRole("region", { name: "已确认的记忆" });
  await pending.getByText(candidate.summary).waitFor();
  await pending.getByText("用短句表达").waitFor();
  await pending.getByText("来源观察（2）").click();
  await pending.getByText("那段解释请改成简洁说明").waitFor();
  await active.getByText(/末尾仍然可读/).waitFor();
  await summary.getByText(/已确认摘要更新于/).waitFor();
  assert.equal(await summary.getByRole("textbox", { name: "偏好内容" }).count(), 0);
  await screenshot(page, "memory-390-dark");
  await summary.getByRole("button", { name: "添加个人偏好" }).click();
  await summary.getByRole("textbox", { name: "偏好内容" }).waitFor();
  await summary.getByRole("button", { name: "取消", exact: true }).click();
  assert.equal(await summary.getByRole("textbox", { name: "记忆正文" }).count(), 0);
  await summary.getByRole("button", { name: "编辑记忆" }).click();
  await summary.getByRole("textbox", { name: "记忆标题" }).fill("验收：回答附上依据");
  await summary.getByRole("textbox", { name: "记忆正文" }).fill("验收：回答附上依据的正文");
  await screenshot(page, "memory-edit-390-dark");
  await summary.getByRole("button", { name: "保存记忆" }).click();
  await active.getByText("验收：回答附上依据", { exact: true }).waitFor();
  await pending.getByRole("button", { name: "编辑候选" }).click();
  await pending.getByRole("textbox", { name: "记忆标题" }).fill("验收：每行一个行动");
  await pending.getByRole("textbox", { name: "记忆正文" }).fill("每行只说明一个行动");
  await pending.getByRole("button", { name: "保存候选" }).click();
  await pending.getByText("验收：每行一个行动").waitFor();
  assert.equal(await active.getByText("验收：每行一个行动").count(), 0);
  await pending.getByRole("button", { name: "确认记忆" }).click();
  await active.getByText("验收：每行一个行动").waitFor();
  await pending.getByText("暂无待确认的记忆。").waitFor();
  assert.equal(await summary.evaluate(el => el.scrollWidth <= el.clientWidth), true);
  assert.equal(await summary.locator(".dara-memory-updated time").evaluate(el => {
    const range = document.createRange();
    range.selectNodeContents(el);
    return range.getClientRects().length;
  }), 1);
});

test("watch delivery reads legacy modes and writes converted quiet hours only after confirmation", async t => {
  const first = { id: "watch-a", metric: "库存测试", goal: "库存测试", paused: false, version: 1, quiet_hours: [14, 23], delivery_mode: "ask" };
  const second = { id: "watch-b", metric: "采购测试", goal: "采购测试", paused: false, version: 1, quiet_hours: [0, 0], delivery_mode: "reply" };
  const proposals = [];
  let applied = 0;
  const page = await context(t, { width: 904, height: 881 }, (path, _, request) => {
    if (path === "/me/watches") return { items: [first, second] };
    if (path === "/memories") return { items: [] };
    if (path === "/suggestions") return [];
    if (path === "/conversations/dara/actions") {
      const operation = request.postDataJSON();
      assert.equal(operation.subscription_id, first.id);
      assert.equal(operation.operation, "preferences");
      proposals.push(operation.preferences);
      return { confirmation_token: "fake-watch-confirm" };
    }
    if (path === "/conversations/dara/actions/confirm") {
      assert.deepEqual(request.postDataJSON(), { token: "fake-watch-confirm" });
      Object.assign(first, proposals.at(-1));
      applied += 1;
      return { ok: true };
    }
  });
  await page.goto(origin + "/settings");
  const settings = page.getByRole("dialog", { name: "设置" });
  await settings.getByRole("button", { name: "关注", exact: true }).click();
  const watch = settings.locator(".dara-settings-row").filter({ hasText: "库存测试" }).first();
  assert.equal(await watch.getByRole("button", { name: "管理", exact: true }).getAttribute("aria-expanded"), "false");
  assert.equal(await watch.getByRole("combobox", { name: "通知方式" }).count(), 0);
  await screenshot(page, "watch-overview-904");
  const legacy = settings.locator(".dara-settings-row").filter({ hasText: "采购测试" }).first();
  await legacy.getByRole("button", { name: "管理", exact: true }).click();
  await legacy.getByRole("option", { name: "直接回复（旧配置）" }).waitFor({ state: "attached" });
  assert.equal(await legacy.getByRole("combobox", { name: "通知方式" }).inputValue(), "reply");
  await watch.getByRole("button", { name: "管理", exact: true }).click();
  assert.equal(await legacy.getByRole("combobox", { name: "通知方式" }).count(), 0);
  await watch.getByText("22:00–次日07:00 · 北京时间（UTC+8）").waitFor();
  const mode = watch.getByRole("combobox", { name: "通知方式" });
  assert.equal(await mode.inputValue(), "ask");
  assert.deepEqual(await mode.locator("option:not(:disabled)").evaluateAll(options => options.map(option => option.value)),
    ["notify", "digest", "silent"]);
  await watch.getByRole("button", { name: "设置免打扰" }).click();
  await watch.getByRole("combobox", { name: "开始时间" }).selectOption("23");
  await watch.getByRole("combobox", { name: "结束时间" }).selectOption("8");
  await screenshot(page, "watch-delivery-904");
  const confirm = settings.getByRole("button", { name: "确认修改关注" });
  await watch.getByRole("button", { name: "保存免打扰时段" }).click();
  await confirm.waitFor();
  assert.deepEqual(proposals.at(-1), { quiet_hours: [15, 0] });
  assert.equal(applied, 0);
  await confirm.click();
  await watch.getByText("23:00–次日08:00 · 北京时间（UTC+8）").waitFor();

  await mode.selectOption("digest");
  await confirm.waitFor();
  assert.deepEqual(proposals.at(-1), { delivery_mode: "digest" });
  await settings.getByRole("button", { name: "取消本次确认" }).click();
  assert.equal(await mode.inputValue(), "ask");
  assert.equal(applied, 1);
  await mode.selectOption("silent");
  await confirm.click();
  await mode.locator("option:checked[value=silent]").waitFor({ state: "attached" });

  await watch.getByRole("button", { name: "设置免打扰" }).click();
  await watch.getByRole("checkbox", { name: "启用免打扰" }).uncheck();
  await watch.getByRole("button", { name: "保存免打扰时段" }).click();
  await confirm.waitFor();
  assert.deepEqual(proposals.at(-1), { quiet_hours: [0, 0] });
  await confirm.click();
  await watch.getByText("已关闭 · 北京时间（UTC+8）").waitFor();
  assert.equal(applied, 3);
  await page.setViewportSize({ width: 390, height: 844 });
  const pane = settings.getByRole("region", { name: "关注", exact: true });
  assert.equal(await pane.evaluate(el => el.scrollWidth <= el.clientWidth), true);
  await screenshot(page, "watch-delivery-390");
});

test("Feishu menu is anchored, verifies a built-in bot and requires separate consent for private chat", async t => {
  const path = "/me/feishu/bots";
  const deployment = { id: "deployment", name: "飞书 CLI", app_id: "cli_example", verified: true,
    upgrade_available: true, selected: true, status: "online", checked_at: "2026-12-09T00:00:00Z" };
  const candidate = { ...deployment, id: "personal", verified: false, selected: false, upgrade_pending: true, upgrade_available: false };
  let items = [deployment], receiving = false;
  const calls = [];
  const page = await context(t, { width: 717, height: 889 }, (url, _query, req) => {
    if (!url.startsWith(path)) return;
    if (req.method() === "POST") {
      calls.push(url);
      if (url === path) {
        assert.deepEqual(req.postDataJSON(), { app_id: deployment.app_id, app_secret: "test-only", name: deployment.name, upgrade_deployment: true });
        items = [deployment, candidate];
      } else if (url === path + "/personal/verify") {
        assert.deepEqual(req.postDataJSON(), {code: "123456"});
        items = [{ ...candidate, verified: true, selected: true, upgrade_pending: false, inbound_can_enable: true }];
      } else if (url === path + "/personal/inbound") {
        assert.deepEqual(req.postDataJSON(), {enabled: true});
        receiving = true;
        items[0].inbound_enabled = true;
      }
    }
    return { enabled: true, delivery_available: true, private_chat_available: true, items,
      selected_id: items.find(bot => bot.selected)?.id, private_chat_status: receiving ? "connected" : "not_enabled" };
  });
  await page.goto(origin + "/settings");
  const pane = page.getByRole("dialog", { name: "设置", exact: true });
  await pane.getByRole("button", {name: "飞书", exact: true}).click();
  const trigger = pane.getByRole("button", {name: "管理飞书 CLI"});
  const menu = pane.getByRole("menu", {name: "管理飞书 CLI"});
  await trigger.click();
  await menu.waitFor();
  const rect = await menu.boundingBox(), anchor = await trigger.boundingBox();
  assert.ok(Math.abs(rect.x + rect.width - anchor.x - anchor.width) <= 6);
  assert.ok(Math.abs(rect.y - anchor.y - anchor.height) <= 6);
  assert.equal(await menu.getByRole("menuitem", {name: "打开飞书机器人"}).getAttribute("href"),
    "https://applink.feishu.cn/client/bot/open?appId=cli_example");
  await screenshot(page, "feishu-menu");
  await page.keyboard.press("Escape");
  await menu.waitFor({state: "hidden"});
  assert.ok(await trigger.evaluate(el => document.activeElement === el));
  await trigger.click();
  await menu.getByRole("menuitem", {name: "检查连接"}).click();
  await pane.getByText(/已更新「飞书 CLI」/).waitFor();
  assert.deepEqual(calls, [path + "/deployment/check"]);
  await trigger.click();
  await menu.getByRole("menuitem", {name: "验证本人私聊"}).click();
  const upgrade = page.getByRole("dialog", {name: "验证本人私聊"});
  assert.equal(await upgrade.locator("input").count(), 1);
  await screenshot(page, "feishu-upgrade");
  await upgrade.getByLabel("应用密钥").fill("test-only");
  await upgrade.getByRole("button", {name: "发送验证码"}).click();
  const verify = page.getByRole("dialog", {name: "验证机器人"});
  await verify.getByLabel("验证码", {exact: true}).waitFor();
  assert.ok(deployment.selected && !candidate.selected);
  await verify.getByRole("button", {name: "关闭弹窗"}).click();
  await pane.getByText("私聊待验证", {exact: true}).waitFor();
  await pane.getByRole("button", {name: "输入验证码"}).click();
  await verify.getByLabel("验证码", {exact: true}).fill("123456");
  await verify.getByRole("button", {name: "验证并连接"}).click();
  await pane.getByRole("button", {name: "允许接收本人私聊"}).click();
  assert.equal(receiving, false);
  await page.getByRole("button", {name: "确认允许"}).click();
  await pane.getByRole("button", {name: "停止接收私聊"}).waitFor();
  assert.ok(receiving);
  assert.deepEqual(calls, [path + "/deployment/check", path, path + "/personal/verify", path + "/personal/inbound"]);
});

test("Feishu bots stay on the account across refresh, switching and disconnecting", async t => {
  const path = "/me/feishu/bots";
  const records = [{ id: "deployment", name: "原有机器人", app_id: "cli_old", verified: true,
    selected: true, status: "online", checked_at: "2026-12-09T00:00:00Z" }];
  const list = () => ({
    enabled: true, delivery_available: true, local_personal_entry: false,
    items: records, selected_id: records.find(bot => bot.selected)?.id ?? null,
  });
  const page = await context(t, { width: 904, height: 881 }, (url, _query, req) => {
    if (url === path && req.method() === "POST") {
      const data = req.postDataJSON();
      assert.deepEqual(data, { name: "个人提醒", app_id: "cli_work", recipient: "owner@example.invalid", app_secret: "test-only" });
      records.push({ id: "work", name: data.name, app_id: data.app_id, selected: false, verified: false,
        status: "unknown", checked_at: null });
    } else if (url === path + "/work/verify") {
      assert.deepEqual(req.postDataJSON(), { code: "123456" });
      records[1].verified = true;
      records[1].status = "online";
      records.forEach(bot => { bot.selected = bot.id === "work"; });
    } else if (url === path + "/deployment/select") {
      records.forEach(bot => { bot.selected = bot.id === "deployment"; });
    } else if (url === path + "/deployment/disconnect") {
      records[0].selected = false;
    } else if (url === path + "/work" && req.method() === "DELETE") {
      records.splice(1, 1);
    }
    if (url === path || url.startsWith(path + "/")) return list();
  });

  async function feishu() {
    await page.getByRole("button", { name: "验收身份的个人设置" }).click();
    await page.getByRole("button", { name: "飞书", exact: true }).click();
    return page.getByRole("region", { name: "飞书", exact: true });
  }
  await page.goto(origin);
  const pane = await feishu();
  const row = name => pane.locator(".dara-settings-row").filter({ has: page.getByText(name, { exact: true }) });
  await row("原有机器人").getByRole("button", { name: "断开", exact: true }).waitFor();
  await pane.getByRole("button", { name: "添加机器人" }).click();
  const add = page.getByRole("dialog", { name: "添加飞书机器人" });
  await add.getByText("在哪里找到这些信息？").click();
  await add.getByText(/复制成员 ID/).waitFor();
  await screenshot(page, "feishu-add");
  await add.getByLabel("机器人名称").fill("个人提醒");
  await add.getByLabel("应用 ID").fill("cli_work");
  await add.getByLabel("应用密钥").fill("test-only");
  await add.getByLabel("你的飞书邮箱").fill("owner@example.invalid");
  await add.getByRole("button", { name: "发送验证码", exact: true }).click();
  const verify = page.getByRole("dialog", { name: "验证机器人" });
  await verify.getByLabel("验证码", { exact: true }).fill("123456");
  await verify.getByRole("button", { name: "验证并连接" }).click();
  await row("个人提醒").getByText(/当前接收提醒/).waitFor();
  await row("原有机器人").getByRole("button", { name: "连接", exact: true }).click();
  await row("原有机器人").getByText(/当前接收提醒/).waitFor();
  await row("原有机器人").getByRole("button", { name: "断开", exact: true }).click();
  await row("原有机器人").getByRole("button", { name: "连接", exact: true }).waitFor();
  await page.reload();
  await feishu();
  await row("个人提醒").getByRole("button", { name: "连接", exact: true }).waitFor();
  assert.equal(await pane.getByText(/当前接收提醒/).count(), 0);
  await pane.getByRole("button", { name: "管理个人提醒" }).click();
  const menu = pane.getByRole("menu", {name: "管理个人提醒"});
  assert.equal(await menu.getByRole("menuitem", {name: "验证本人私聊"}).count(), 0);
  await menu.getByRole("menuitem", { name: "删除机器人", exact: true }).click();
  await screenshot(page, "feishu-delete");
  assert.equal(records.length, 2);
  await page.getByRole("button", { name: "确认删除" }).click();
  await row("个人提醒").waitFor({ state: "detached" });
  await page.setViewportSize({ width: 390, height: 844 });
  assert.equal(await pane.evaluate(el => el.scrollWidth <= el.clientWidth), true);
  assert.equal(records.length, 1);
  await pane.getByRole("button", { name: "管理原有机器人" }).click();
  const narrow = pane.getByRole("menu", {name: "管理原有机器人"});
  await narrow.waitFor();
  assert.ok(await narrow.evaluate(el => el.getBoundingClientRect().right <= innerWidth && el.getBoundingClientRect().left >= 0));
  await screenshot(page, "feishu-menu-narrow");
  await page.keyboard.press("Escape");
  await pane.getByRole("button", { name: "添加机器人" }).click();
  await add.getByText("在哪里找到这些信息？").click();
  assert.ok(await add.evaluate(el => el.scrollWidth <= el.clientWidth));
  await add.getByRole("button", { name: "取消" }).click();
  assert.equal(records.length, 1);
});

for (const theme of ["light", "dark"]) {
  test(`Feishu menu fits and keeps keyboard focus through resize and zoom (${theme})`, async t => {
    const page = await context(t, { width: 904, height: 881 }, path => path === "/me/feishu/bots" ? {
      enabled: true, delivery_available: true, selected_id: "test",
      items: [{ id: "test", name: "验收机器人", app_id: "cli_test", verified: true, selected: true, status: "online" }],
    } : undefined);
    await page.addInitScript(value => localStorage.setItem("daraos-harness-theme:settings-browser", value), theme);
    await page.goto(origin + "/settings");
    const settings = page.getByRole("dialog", { name: "设置", exact: true });
    await settings.getByRole("button", { name: "飞书", exact: true }).click();
    assert.equal(await page.locator(".dara-workspace").getAttribute("data-theme"), theme);
    const trigger = settings.getByRole("button", { name: "管理验收机器人" });
    const menu = settings.getByRole("menu", { name: "管理验收机器人" });
    const firstItem = menu.getByRole("menuitem", { name: "打开飞书机器人" });
    const lastItem = menu.getByRole("menuitem", { name: "删除机器人" });

    for (const width of [904, 717, 390, 320]) {
      await page.setViewportSize({ width, height: 844 });
      await trigger.focus();
      await page.keyboard.press("Enter");
      await menu.waitFor();
      const box = await menu.boundingBox();
      assert.ok(box.x >= 0 && box.x + box.width <= width && box.y >= 0 && box.y + box.height <= 844,
        `menu outside the ${width}px viewport: ${JSON.stringify(box)}`);
      assert.equal(await firstItem.evaluate(el => document.activeElement === el), true);
      await page.keyboard.press("End");
      assert.equal(await lastItem.evaluate(el => document.activeElement === el), true);
      await page.keyboard.press("ArrowDown");
      assert.equal(await firstItem.evaluate(el => document.activeElement === el), true);
      await screenshot(page, `feishu-menu-${theme}-${width}`);
      await page.keyboard.press("Escape");
      await menu.waitFor({ state: "hidden" });
      assert.equal(await trigger.evaluate(el => document.activeElement === el), true);
      assert.equal(await settings.evaluate(el => el.open), true);
    }

    await page.setViewportSize({ width: 904, height: 844 });
    await trigger.click();
    await menu.waitFor();
    await page.keyboard.press("End");
    await page.setViewportSize({ width: 320, height: 540 });
    const fitsViewport = () => {
      const box = document.querySelector('[role="menu"]:popover-open')?.getBoundingClientRect();
      const { offsetLeft, offsetTop, width, height } = visualViewport;
      return box?.width > 0 && box.left >= offsetLeft && box.right <= offsetLeft + width
        && box.top >= offsetTop && box.bottom <= offsetTop + height;
    };
    await page.waitForFunction(fitsViewport);
    assert.equal(await lastItem.evaluate(el => document.activeElement === el), true);
    const session = await page.context().newCDPSession(page);
    await session.send("Emulation.setPageScaleFactor", { pageScaleFactor: 2 });
    assert.equal(await page.evaluate(() => visualViewport.scale), 2);
    await page.waitForFunction(fitsViewport);
    assert.equal(await lastItem.evaluate(el => document.activeElement === el), true);
    await screenshot(page, `feishu-menu-${theme}-zoom`);
    await session.send("Emulation.setPageScaleFactor", { pageScaleFactor: 1 });
    await settings.getByRole("heading", { name: "飞书", exact: true }).click();
    await menu.waitFor({ state: "hidden" });
    assert.equal(await trigger.getAttribute("aria-expanded"), "false");
    assert.equal(await settings.evaluate(el => el.open), true);
  });
}

test("personal memory adds facts with local expiry and persists typed display preferences", async t => {
  const confirmed = [];
  const page = await context(t, { width: 904, height: 881 }, (path, _url, request) => {
    if (path === "/me/memory") return { confirmed, candidates: [] };
    if (path === "/memories") {
      const data = request.postDataJSON();
      const id = "memory-" + confirmed.length;
      const record = { ...data, id, status: "confirmed", source: "manual", pinned: data.tags.includes("pinned"),
        display_slot: data.tags.find(tag => tag.startsWith("display.")) };
      confirmed.push(record);
      return record;
    }
    if (path === "/memories/memory-0") return { text: confirmed[0].text, record: confirmed[0] };
    if (path === "/memories/memory-0/revise") {
      const patch = request.postDataJSON();
      confirmed[0] = { ...confirmed[0], ...patch, pinned: patch.tags.includes("pinned") };
      return confirmed[0];
    }
  });
  await page.goto(origin + "/settings");
  const settings = page.getByRole("dialog", { name: "设置", exact: true });
  await settings.getByRole("button", { name: "记忆", exact: true }).click();
  await settings.getByRole("button", { name: "打开记忆摘要" }).click();
  const summary = page.getByRole("dialog", { name: "记忆摘要" });
  await summary.getByRole("button", { name: "添加个人事实" }).click();
  await summary.getByLabel("记忆标题").fill("合成会议");
  await summary.getByLabel("事实正文").fill("会议识别码 79384");
  await summary.getByLabel(/到期时间/).fill("2030-09-22T18:45");
  const storedDate = await page.evaluate(() => new Date("2030-09-22T18:45").toISOString());
  await summary.getByRole("checkbox", { name: "置顶这条记忆" }).check();
  await summary.getByRole("button", { name: "保存事实" }).click();
  await summary.getByText("会议识别码 79384").waitFor();
  assert.equal(confirmed[0].kind, "fact");
  assert.equal(confirmed[0].expires_at, storedDate);
  assert.equal(confirmed[0].pinned, true);
  await summary.getByRole("button", { name: "编辑记忆" }).click();
  await summary.getByRole("checkbox", { name: "置顶这条记忆" }).uncheck();
  await summary.getByLabel(/到期时间/).fill("");
  await summary.getByRole("button", { name: "保存记忆" }).click();
  await summary.getByRole("button", { name: "添加个人偏好" }).click();
  await summary.getByLabel("偏好用途").selectOption("display.language");
  await summary.getByLabel("报告语言", { exact: true }).selectOption("en");
  await summary.getByRole("button", { name: "保存偏好" }).click();
  await summary.getByText("英文", { exact: true }).waitFor();
  assert.equal(confirmed[0].expires_at, null);
  assert.equal(confirmed[0].pinned, false);
  assert.deepEqual(confirmed[1].tags, ["display.language"]);
  assert.equal(confirmed[1].text, "en");
});

for (const theme of ["light", "dark"]) {
  test(`ordinary memory explains when it applies and supports cancel, pause, and withdrawal (${theme})`, async t => {
    let enabled = true;
    const confirmed = [];
    const writes = [];
    const page = await context(t, { width: 904, height: 881 }, (path, _url, request) => {
      if (path === "/me") {
        if (request.method() === "PATCH") {
          const data = request.postDataJSON();
          writes.push(data);
          enabled = data.use_memory;
        }
        return { nickname: "验收身份", use_memory: enabled };
      }
      if (path === "/dialogue/skills") return { items: [], personal_advice: 1 };
      if (path === "/me/memory") return { confirmed, candidates: [] };
      if (path === "/memories" && request.method() === "POST") {
        const data = request.postDataJSON();
        writes.push(data);
        confirmed.push({ ...data, id: "manual", source: "manual", status: "confirmed" });
        return confirmed[0];
      }
      if (path === "/memories/manual/forget" && request.method() === "POST") {
        writes.push(path);
        return confirmed.pop();
      }
    });
    await page.addInitScript(value => localStorage.setItem("daraos-harness-theme:settings-browser", value), theme);
    await page.goto(origin + "/settings");
    const settings = page.getByRole("dialog", { name: "设置", exact: true });
    await settings.getByRole("button", { name: "记忆", exact: true }).click();
    assert.equal(await page.locator(".dara-workspace").getAttribute("data-theme"), theme);
    const settingsPage = settings.getByRole("region", { name: "记忆偏好" });
    await settingsPage.getByText(/普通聊天和 Dara 会按话题参考相关的已确认记忆/).waitFor();
    await settingsPage.getByText(/数据报告采用已确认的展示偏好/).waitFor();
    await settingsPage.getByText(/定时简报需在对应任务里单独允许使用偏好/).waitFor();
    await settingsPage.getByText(/关闭后暂停使用，已保存的记忆仍保留/).waitFor();
    await settings.getByRole("button", { name: "管理天气城市" }).waitFor();
    await screenshot(page, `memory-scope-${theme}`);
    await settingsPage.getByRole("button", { name: "打开记忆摘要" }).click();
    const summary = page.getByRole("dialog", { name: "记忆摘要" });
    const add = summary.getByRole("button", { name: "添加个人偏好" });
    const title = summary.getByRole("textbox", { name: "记忆标题", exact: true });
    const body = summary.getByRole("textbox", { name: "偏好内容", exact: true });
    const save = summary.getByRole("button", { name: "保存偏好", exact: true });
    await add.press("Enter");
    const help = summary.getByText(/标题写清在什么情况下适用，正文写具体偏好、限制或取舍/);
    await help.waitFor();
    const helpId = await help.getAttribute("id");
    assert.ok(helpId);
    assert.equal(await title.getAttribute("aria-describedby"), helpId);
    assert.equal(await body.getAttribute("aria-describedby"), helpId);
    for (const width of [904, 717, 390, 320]) {
      await page.setViewportSize({ width, height: 844 });
      assert.ok(await summary.evaluate(dialog => dialog.scrollWidth <= dialog.clientWidth));
      await screenshot(page, `memory-preference-${theme}-${width}`);
    }
    assert.equal(await save.isEnabled(), false);
    await title.fill("比较方案时");
    await title.press("Tab");
    assert.ok(await body.evaluate(el => document.activeElement === el));
    await body.fill("优先说明时间成本，遇到紧急任务时先列最短路径。");
    await summary.getByRole("button", { name: "取消", exact: true }).press("Enter");
    await add.waitFor();
    assert.deepEqual(writes, []);
    await add.press("Enter");
    assert.equal(await title.inputValue(), "");
    await title.fill("比较方案时");
    await body.fill("优先说明时间成本，紧急情况先列最短路径。");
    await save.press("Enter");
    await summary.getByText("优先说明时间成本，紧急情况先列最短路径。", { exact: true }).waitFor();
    assert.deepEqual(writes, [{ kind: "preference", summary: "比较方案时",
      text: "优先说明时间成本，紧急情况先列最短路径。", tags: [], expires_at: null }]);
    await summary.getByRole("button", { name: "关闭弹窗" }).press("Enter");
    await settingsPage.getByRole("switch", { name: "启用记忆", checked: true }).press("Space");
    await settingsPage.getByRole("switch", { name: "启用记忆", checked: false }).waitFor();
    assert.deepEqual(writes.at(-1), { use_memory: false });
    await settingsPage.getByRole("button", { name: "打开记忆摘要" }).click();
    await summary.getByText("比较方案时", { exact: true }).waitFor();
    const forget = summary.getByRole("button", { name: "忘记记忆" });
    page.once("dialog", dialog => dialog.dismiss());
    await forget.press("Enter");
    await summary.getByText("比较方案时", { exact: true }).waitFor();
    assert.equal(writes.length, 2);
    page.once("dialog", dialog => dialog.accept());
    await forget.press("Enter");
    await summary.getByText("暂无已确认的记忆。").waitFor();
    assert.equal(writes.at(-1), "/memories/manual/forget");
  });
}

test("a candidate describes its scope, keeps edits pending, and requires explicit confirmation", async t => {
  let candidate = { id: "candidate", status: "candidate", source: "inferred", kind: "preference",
    summary: "写说明", text: "简明一些" };
  const writes = [];
  const page = await context(t, { width: 390, height: 844 }, (path, _url, request) => {
    if (path === "/me/memory") return candidate.status === "candidate"
      ? { candidates: [candidate], confirmed: [] } : { candidates: [], confirmed: [candidate] };
    if (path === "/memories/candidate") return { text: candidate.text, record: { tags: ["fixture"] } };
    if (path === "/memories/candidate/revise") {
      const data = request.postDataJSON();
      writes.push({ path, data });
      candidate = { ...candidate, ...data, id: "revised" };
      return candidate;
    }
    if (path === "/memories/revised/confirm") {
      writes.push({ path });
      candidate = { ...candidate, status: "confirmed" };
      return candidate;
    }
  });
  await page.goto(origin + "/settings");
  const settings = page.getByRole("dialog", { name: "设置", exact: true });
  await settings.getByRole("button", { name: "记忆", exact: true }).click();
  await settings.getByRole("button", { name: "打开记忆摘要" }).click();
  const summary = page.getByRole("dialog", { name: "记忆摘要" });
  const pending = summary.getByRole("region", { name: "待确认的记忆" });
  const active = summary.getByRole("region", { name: "已确认的记忆" });
  await pending.getByText(/候选在确认前不会用于个性化/).waitFor();
  await pending.getByRole("button", { name: "编辑候选" }).press("Enter");
  await pending.getByText(/标题写清在什么情况下适用，正文写具体偏好、限制或取舍/).waitFor();
  await pending.getByRole("textbox", { name: "记忆标题", exact: true }).fill("写操作说明时");
  await pending.getByRole("textbox", { name: "记忆正文", exact: true }).fill("列出必要步骤，遇到高风险操作时补充失败后的恢复方法。");
  await screenshot(page, "memory-candidate-390");
  await pending.getByRole("button", { name: "保存候选" }).press("Enter");
  await pending.getByText("写操作说明时", { exact: true }).waitFor();
  await active.getByText("暂无已确认的记忆。").waitFor();
  assert.deepEqual(writes, [{ path: "/memories/candidate/revise", data: { summary: "写操作说明时",
    text: "列出必要步骤，遇到高风险操作时补充失败后的恢复方法。", tags: ["fixture"], expires_at: null } }]);
  await pending.getByRole("button", { name: "确认记忆" }).press("Enter");
  await active.getByText("写操作说明时", { exact: true }).waitFor();
  await pending.getByText("暂无待确认的记忆。").waitFor();
  assert.deepEqual(writes.at(-1), { path: "/memories/revised/confirm" });
});
