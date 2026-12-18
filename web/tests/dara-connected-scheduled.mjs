import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const evidence = process.env.DARA_SCHEDULED_EVIDENCE;
const token = "scheduled-test-token";
const account = "scheduled-test";
const base = "/me/scheduled-tasks";
const dara = { id: "dara", title: "Dara", kind: "dara", pinned: false, new_reminders: 3 };
const ordinary = { id: "conv_ordinary", title: "合成普通聊天", kind: "ordinary", pinned: false };
const time = "2029-12-10T00:00:00Z";
const legacy = { id: "legacy", name: "现有验收公告", url: "https://example.org/old", interval_minutes: 60, paused: true,
  next_check_at: null, last_checked_at: null, last_changed_at: null, last_error: null, last_status: "pending", latest_change: null };
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(async () => { await browser?.close(); });

async function context(t, handle, { dark = false, viewport = { width: 904, height: 881 } } = {}) {
  const ctx = await browser.newContext({ viewport, timezoneId: "Asia/Shanghai" });
  t.after(() => ctx.close());
  const page = await ctx.newPage();
  page.setDefaultTimeout(9000);
  await page.addInitScript(({ token, account, dark }) => {
    sessionStorage.setItem("daraos-harness-session", token);
    if (dark) localStorage.setItem("daraos-harness-theme:" + account, "dark");
  }, { token, account, dark });
  await page.route("**/api/harness/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace("/api/harness", "");
    const fixtures = {
      "/auth/feishu/session": { enabled: true, remembered: false },
      "/me/session": { account_id: account, login_method: "bearer" },
      "/me": { nickname: "定时任务验收身份", use_memory: true },
      "/me/model/profiles": { items: [{ id: "paper-model", name: "论文验收模型" }] },
      "/conversations": { items: [ordinary] },
      "/conversations/dara": dara,
      "/conversations/conv_ordinary": ordinary,
      "/projects": { items: [] },
      "/dialogue/skills": { items: [] },
      "/suggestions": [],
      "/me/web-watches": { items: [legacy], allowed_intervals: [15, 60], can_schedule: true },
    };
    if (path !== "/auth/feishu/session") assert.equal(request.headers().authorization, "Bearer " + token);
    const reply = await handle(path, url, request);
    await route.fulfill(reply ?? (fixtures[path] ? { json: fixtures[path] } : { status: 404 }));
  });
  return page;
}

const response = json => ({ json });
const weekly = { kind: "weekly", timezone: "Asia/Shanghai", local_time: "09:30", weekday: 1 };
const pick = (page, name) => page.getByRole("button", { name, exact: true });
const form = (page, name = "新建定时任务") => page.getByRole("dialog", { name, exact: true });
async function capture(page, label) {
  if (evidence) await page.screenshot({ path: evidence + "/" + label + ".png", animations: "disabled" });
}

test("natural plan clarification, explicit review, saved active lists, pause/resume and legacy tasks", async t => {
  let created;
  const edits = [];
  const page = await context(t, (path, url, req) => {
    if (path === base && req.method() === "GET") return response({ can_schedule: true, items: created ? [created] : [] });
    if (path === base + "/preview") {
      const { instruction, schedule, delivery, model_profile_id } = req.postDataJSON();
      assert.equal(schedule, null);
      if (instruction.includes("公告")) return response({ spec: null, needs_clarification: "请补充公告的完整公开地址。" });
      assert.equal(model_profile_id, "paper-model");
      return response({ needs_clarification: null, spec: {
        kind: "paper_search", name: "每周新论文", source: { query: "long-term memory", lookback_days: 7 },
        schedule: weekly, instruction, delivery, model_profile_id,
      } });
    }
    if (path === base && req.method() === "POST") {
      assert.deepEqual(req.postDataJSON().schedule, weekly);
      assert.deepEqual(req.postDataJSON().delivery, { web: true, feishu: true });
      assert.equal(req.postDataJSON().use_preferences, true);
      assert.equal(req.postDataJSON().source.query, "agent memory");
      created = { ...req.postDataJSON(), id: "rule", status: "enabled", next_run_at: time };
      return response(created);
    }
    if (path === base + "/rule" && req.method() === "PATCH") {
      const body = req.postDataJSON();
      edits.push(body);
      created = { ...created, ...body, status: body.paused === undefined ? created.status : body.paused ? "paused" : "enabled" };
      return response(created);
    }
    if (path === base + "/rule/runs") return response({ items: [] });
  });
  await page.goto(origin);
  await page.getByRole("complementary", { name: "聊天侧栏" }).getByRole("link", { name: "定时任务", exact: true }).click();
  await page.getByText("原有定时网页", { exact: true }).click();
  await page.getByRole("article", { name: legacy.name }).getByText("已暂停").waitFor();
  assert.equal(await pick(page, "每日天气").count(), 0);
  await pick(page, "新建任务").click();
  const dialog = form(page);
  await dialog.getByLabel("说明", { exact: true }).fill("关心公告的变化");
  await pick(dialog, "理解说明").click();
  await dialog.getByRole("alert").getByText("请补充公告的完整公开地址。").waitFor();
  assert.equal(await dialog.getByLabel("说明", { exact: true }).inputValue(), "关心公告的变化");
  await dialog.getByLabel("说明", { exact: true }).fill("每周一中国时间 9:30 推荐近期关于长期记忆的 arXiv 论文");
  await dialog.getByText("高级设置", { exact: true }).click();
  await dialog.getByLabel("本人飞书", { exact: true }).check();
  await dialog.getByLabel("模型", { exact: true }).selectOption("paper-model");
  await pick(dialog, "理解说明").click();
  await dialog.getByRole("heading", { name: "任务计划" }).waitFor();
  assert.equal(await dialog.getByLabel("重复", { exact: true }).inputValue(), "weekly");
  assert.equal(await dialog.getByLabel("执行时间", { exact: true }).inputValue(), "09:30");
  await dialog.getByLabel("arXiv 搜索主题").fill("agent memory");
  await dialog.getByLabel("用已确认的手工偏好推荐论文").check();
  await capture(page, "scheduled-plan-light-904");
  await pick(dialog, "创建任务").click();
  const section = page.getByRole("region", { name: "每周新论文", exact: true });
  await section.getByRole("heading", { name: "运行记录" }).waitFor();
  await pick(section, "暂停").click();
  await page.getByRole("region", { name: "已暂停", exact: true }).getByRole("button", { name: /每周新论文/ }).waitFor();
  await pick(section, "恢复").click();
  await page.getByRole("region", { name: "已开启", exact: true }).getByRole("button", { name: /每周新论文/ }).waitFor();
  await pick(section, "编辑").click();
  await form(page, "编辑定时任务").getByLabel("执行时间", { exact: true }).fill("10:00");
  await pick(form(page, "编辑定时任务"), "保存修改").click();
  await section.getByText(/星期一 10:00/).waitFor();
  assert.deepEqual(edits.slice(0, 2), [{ paused: true }, { paused: false }]);
  assert.equal(edits[2].schedule.local_time, "10:00");
  await capture(page, "scheduled-index-light-904");
});

test("mobile dark once uses the selected time zone and deletion asks for confirmation", async t => {
  let created;
  let removed = false;
  const page = await context(t, (path, url, req) => {
    if (path === base && req.method() === "GET") return response({ can_schedule: true, items: created ? [created] : [] });
    if (path === base + "/preview") return response({ needs_clarification: null, spec: {
      ...req.postDataJSON(), kind: "web_change", name: "合成网页提醒", source: { url: "https://example.org/public" },
    } });
    if (path === base && req.method() === "POST") {
      assert.deepEqual(req.postDataJSON().schedule, { kind: "once", timezone: "Asia/Shanghai", at: "2031-01-17T05:15:00.000Z" });
      created = { ...req.postDataJSON(), id: "one-time", status: "enabled" };
      return response(created);
    }
    if (path === base + "/one-time/runs") return response({ items: [] });
    if (path === base + "/one-time" && req.method() === "DELETE") { created = undefined; removed = true; return response({ deleted: true }); }
  }, { dark: true, viewport: { width: 390, height: 844 } });
  await page.goto(origin + "/scheduled");
  await pick(page, "新建任务").click();
  const dialog = form(page);
  await dialog.getByLabel("说明", { exact: true }).fill("检查 https://example.org/public 的变化");
  await dialog.getByLabel("重复", { exact: true }).selectOption("once");
  await dialog.getByLabel("时区", { exact: true }).selectOption("Asia/Shanghai");
  await dialog.getByLabel("执行时间", { exact: true }).fill("2031-01-17T13:15");
  await pick(dialog, "理解说明").click();
  await dialog.getByRole("heading", { name: "任务计划" }).waitFor();
  assert.equal(await dialog.evaluate(node => node.scrollWidth <= node.clientWidth), true);
  assert.equal(await page.locator(".dara-workspace").getAttribute("data-theme"), "dark");
  await capture(page, "scheduled-plan-dark-390");
  await pick(dialog, "创建任务").click();
  const region = page.getByRole("region", { name: "合成网页提醒", exact: true });
  await region.getByRole("heading", { name: "合成网页提醒" }).waitFor();
  assert.equal(await page.getByRole("main").evaluate(node => node.scrollWidth <= node.clientWidth), true);
  await pick(region, "删除").click();
  const remove = form(page, "删除定时任务");
  await pick(remove, "取消").click();
  assert.equal(removed, false);
  await pick(region, "删除").click();
  await pick(remove, "确认删除").click();
  await page.getByRole("region", { name: "已开启", exact: true }).getByText("暂无任务", { exact: true }).waitFor();
  assert.equal(removed, true);
});

test("a completed run opens the exact old Dara message and supports secured history and quote", async t => {
  const old = "scheduledrun_anchor";
  const paper = { title: "合成论文来源", url: "https://arxiv.org/abs/2401.00001" };
  const topic = "新论文推荐 · 已完成合成任务";
  const around = [];
  let removed = false;
  let browse = 0;
  let posted;
  const initial = { id: "complete", name: "已完成合成任务", status: "completed", instruction: "找新论文",
    kind: "paper_search", source: { query: "memory", lookback_days: 7 }, schedule: weekly,
    delivery: { web: true, feishu: true }, model_profile_id: null, last_run_at: time };
  const summary = "旧运行的原消息\n\n• " + paper.title + "\n保留原论文的推荐理由。";
  const notice = { kind: "scheduled_task", topic, summary, sources: [paper], delivery: { channel: "feishu", status: "failed" } };
  const oldMessage = { id: old, kind: "reminder", position: 4, version: 1, status: "succeeded", notice };
  const nearby = [{ id: "other-previous", kind: "user", text: "定位前一条", position: 3, version: 1 }, oldMessage,
    { id: "other-next", kind: "user", text: "定位后一条", position: 5, version: 1 }];
  const page = await context(t, (path, url, req) => {
    if (path === base) return response({ can_schedule: true, items: [initial] });
    if (path === base + "/complete/runs") return response({ items: [{ id: old, status: "recommended", created_at: time,
      scheduled_at: time, summary: "旧运行的原消息", sources: [paper], message_id: old, delivery: { web: "recorded", feishu: "failed" } }] });
    if (path === "/conversations/dara/browse") { browse++; return response({ new_reminders: 0 }); }
    if (path === "/conversations/dara/reminders/" + old) return response({ ...notice, decision: { summary: notice.summary }, task_id: initial.id });
    if (path === "/conversations/dara/messages") {
      if (req.method() === "POST") { posted = req.postDataJSON(); return { status: 202, json: { message_id: "msg_followup" } }; }
      const mid = url.searchParams.get("around");
      if (mid) {
        around.push(mid);
        return removed ? { status: 404 } : response({ items: nearby, anchor_id: old, before: "older", after: "revision-100" });
      }
      if (url.searchParams.get("before") === "older") return response({ items: [{ id: "earliest", kind: "user", text: "更早的上一页", position: 1, version: 1 }] });
      return response({ items: [{ id: "latest", kind: "user", text: "最新对话末尾", position: 100, version: 1 }], after: "revision-100" });
    }
    if (path === "/conversations/conv_ordinary/messages") return response({
      items: [{ id: "msg_ordinary:assistant", kind: "assistant", text: "普通对话里的旧答复", position: 2, version: 1, status: "succeeded" }],
      anchor_id: "msg_ordinary:assistant",
    });
  });
  await page.goto(origin + "/scheduled");
  await page.getByRole("region", { name: "已完成", exact: true }).getByRole("button", { name: /已完成合成任务/ }).click();
  await page.getByRole("heading", { name: "运行记录" }).waitFor();
  await page.getByText("Dara 已记录 · 飞书投递失败").waitFor();
  assert.equal(await page.getByRole("link", { name: paper.title }).getAttribute("href"), paper.url);
  await page.getByRole("link", { name: "在 Dara 中查看" }).click();
  const saved = origin + "/chat/dara?message=" + old;
  const target = page.getByRole("region", { name: "已定位的原消息" });
  await target.getByRole("button", { name: new RegExp(topic) }).waitFor();
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute("aria-label")), "已定位的原消息");
  assert.equal(page.url(), saved);
  assert.equal(await page.getByText("最新对话末尾", { exact: true }).count(), 0);
  assert.equal(browse, 0);
  await pick(page, "加载更早消息").click();
  await page.getByText("更早的上一页").waitFor();
  await page.reload();
  await target.getByRole("button", { name: new RegExp(topic) }).waitFor();
  assert.equal(page.url(), saved);
  assert.deepEqual(around, [old, old]);
  assert.equal(browse, 0);
  await capture(page, "scheduled-dara-anchor-904");
  await target.getByRole("button", { name: new RegExp(topic) }).click();
  const detail = page.getByRole("dialog", { name: "提醒详情" });
  const paperLink = detail.getByRole("link", { name: paper.title, exact: true });
  await paperLink.waitFor();
  assert.equal(await paperLink.getAttribute("href"), paper.url);
  assert.equal(await detail.getByText(paper.title, { exact: false }).count(), 1);
  await detail.getByText(/保留原论文的推荐理由/).waitFor();
  await capture(page, "reminder-detail");
  await page.context().route(paper.url, route => route.fulfill({ body: "Synthetic paper landing page" }));
  const [paperTab] = await Promise.all([page.waitForEvent("popup"), paperLink.click()]);
  await paperTab.waitForURL(paper.url);
  await paperTab.close();
  assert.equal(await detail.getByRole("button", { name: "有用", exact: true }).count(), 0);
  await pick(detail, "在 Dara 中追问").click();
  await page.getByRole("textbox", { name: "消息" }).fill("请追问这条旧提醒");
  await pick(page, "发送").click();
  await page.waitForURL(origin + "/chat/dara");
  assert.equal(posted.reply_to, old);
  await page.getByText("最新对话末尾", { exact: true }).waitFor();

  removed = true;
  await page.goto(saved);
  await page.getByRole("alert").getByText("这条消息已清除、删除或不再可访问。").waitFor();
  assert.equal(await page.getByText(topic, { exact: false }).count(), 0);
  await page.goto(origin + "/chat/conv_ordinary?message=msg_ordinary%3Aassistant");
  await target.getByText("普通对话里的旧答复").waitFor();
  await page.reload();
  await target.getByText("普通对话里的旧答复").waitFor();
});



test("saved public event titles link to their source within the description on a narrow screen", async t => {
  const id = "scheduledrun_public_events";
  const topic = "周末公开活动";
  const event = { title: "展览开放活动", url: "https://example.org/exhibition" };
  const other = { title: "活动主办方", url: "https://example.org/organizer" };
  const invalid = { title: "无有效来源的活动", url: "javascript:void(0)" };
  const summary = `公开活动建议\n\n1. ${event.title}\n本周六开放。\n\n2. ${invalid.title}\n日期未核实。`;
  const notice = { kind: "scheduled_task", topic, summary, sources: [event, invalid, other] };
  const page = await context(t, path => {
    if (path === "/conversations/dara/messages") return response({ items: [
      { id, kind: "reminder", position: 1, version: 1, status: "succeeded", notice },
    ] });
    if (path === "/conversations/dara/reminders/" + id) return response({ ...notice, decision: { summary } });
  }, { dark: true, viewport: { width: 390, height: 844 } });
  await page.goto(origin + "/chat/dara");
  await page.getByRole("button", { name: new RegExp(topic) }).click();
  const detail = page.getByRole("dialog", { name: "提醒详情" });
  const eventLink = detail.getByRole("link", { name: event.title, exact: true });
  await eventLink.waitFor();
  assert.equal(await eventLink.getAttribute("href"), event.url);
  assert.equal(await eventLink.getAttribute("target"), "_blank");
  assert.equal(await eventLink.locator("..").textContent(), event.title + " ↗\n本周六开放。");
  assert.equal(await detail.getByRole("link", { name: invalid.title }).count(), 0);
  await detail.getByText(/日期未核实/).waitFor();
  assert.equal(await detail.getByRole("list", { name: "推荐来源" }).getByRole("link", { name: other.title }).getAttribute("href"), other.url);
  assert.equal(await detail.evaluate(node => node.scrollWidth <= node.clientWidth), true);
  await capture(page, "scheduled-event-links-dark-390");
});
test("suggestions render the actual local cutoff and accept, keep or dismiss explicitly", async t => {
  const expiry = "2029-12-02T23:59:59+00:00";
  const suggestions = ["本周验收", "长期验收", "忽略验收"].map((text, index) => ({
    id: "hint-" + index, text, this_week_expires_at: expiry, evidence: [],
    watch_candidates: [{ query_index: 0, monitorable: true, numeric_columns: ["净额"] }],
  }));
  const mutations = [];
  const page = await context(t, (path, _url, request) => {
    if (path === "/me/scheduled-tasks") return response({ items: [], can_schedule: true });
    if (path === "/suggestions") return response(suggestions);
    if (path === "/suggestions/hint-0/accept" || path === "/suggestions/hint-1/accept") {
      const input = request.postDataJSON();
      mutations.push([path, input.only_this_week, input.watch]);
      return response({ subscription: { expires_at: input.only_this_week ? expiry : null } });
    }
    if (path === "/suggestions/hint-2/dismiss") {
      mutations.push([path]);
      return response({ status: "dismissed" });
    }
  });
  await page.goto(origin + "/scheduled");
  const region = page.getByRole("region", { name: "关注建议" });
  await region.getByText("关注建议 · 本周验收", { exact: true }).click();
  const temporary = region.locator("details").filter({ hasText: "本周验收" });
  await temporary.getByLabel("关注指标").selectOption("0");
  const deadline = temporary.locator("time");
  await temporary.getByText(/12月3日.*07:59:59/).waitFor();
  assert.equal(await deadline.getAttribute("datetime"), expiry);
  await temporary.getByRole("button", { name: "仅本周接受", exact: true }).click();
  await region.getByText(/已接受关注建议.*12月3日.*07:59:59/).waitFor();
  await region.getByText("关注建议 · 长期验收", { exact: true }).click();
  const long = region.locator("details").filter({ hasText: "长期验收" });
  await long.getByLabel("关注指标").selectOption("0");
  await long.getByRole("button", { name: "长期接受", exact: true }).click();
  await region.getByText("已长期接受关注建议。", { exact: true }).waitFor();
  await region.getByText("关注建议 · 忽略验收", { exact: true }).click();
  await region.getByRole("button", { name: "忽略建议", exact: true }).click();
  await region.getByText("暂无新的关注建议。", { exact: true }).waitFor();
  assert.deepEqual(mutations, [
    ["/suggestions/hint-0/accept", true, { query_index: 0, column: "净额", min_relative_change: 0.05 }],
    ["/suggestions/hint-1/accept", false, { query_index: 0, column: "净额", min_relative_change: 0.05 }],
    ["/suggestions/hint-2/dismiss"],
  ]);
});


test("returning to an open historical anchor revalidates access and discards late older pages", async t => {
  const mid = "scheduledrun_revalidate";
  let visible = true;
  let generation = 1;
  let aroundReads = 0;
  let timelineReads = 0;
  let browseWrites = 0;
  let conversationReads = 0;
  let releaseOlder;
  const late = new Promise(resolve => { releaseOlder = resolve; });
  t.after(() => releaseOlder());
  const page = await context(t, async (path, url, request) => {
    if (path === "/conversations/dara/browse") {
      browseWrites++;
      return response({ new_reminders: 0 });
    }
    if (path === "/conversations/dara" && request.method() === "GET") {
      conversationReads++;
      return response(dara);
    }
    if (path !== "/conversations/dara/messages") return;
    if (url.searchParams.get("around") === mid) {
      aroundReads++;
      if (!visible) return { status: 404 };
      return response({
        anchor_id: mid, before: "older-first", after: "newest",
        items: [{ id: mid, kind: "reminder", position: 50, version: generation, status: "succeeded",
          notice: { kind: "scheduled_task", topic: "原提醒版本 " + generation } }],
      });
    }
    if (url.searchParams.get("before") === "older-first") return response({
      before: "older-second",
      items: [{ id: "older-retained", kind: "user", text: "已经加载的更早消息", position: 20, version: 1 }],
    });
    if (url.searchParams.get("before") === "older-second") {
      await late;
      return response({ items: [{ id: "too-late", kind: "user", text: "撤权后返回的旧页", position: 10, version: 1 }] });
    }
    timelineReads++;
    return response({ items: [], after: "newest" });
  });

  await page.goto(origin + "/chat/dara?message=" + mid);
  await page.getByRole("region", { name: "已定位的原消息" }).getByText(/原提醒版本 1/).waitFor();
  await pick(page, "加载更早消息").click();
  await page.getByText("已经加载的更早消息").waitFor();
  const initialAround = aroundReads;
  generation = 2;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.getByText(/原提醒版本 2/).waitFor();
  assert.ok(aroundReads > initialAround);
  await page.getByText("已经加载的更早消息").waitFor();

  const waitingOlder = page.waitForRequest(request => new URL(request.url()).searchParams.get("before") === "older-second");
  await pick(page, "加载更早消息").click();
  const olderRequest = await waitingOlder;
  const cancelledOlder = page.waitForEvent("requestfailed", request => request === olderRequest);
  visible = false;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.getByRole("alert").getByText("这条消息已清除、删除或不再可访问。").waitFor();
  releaseOlder();
  assert.match((await cancelledOlder).failure().errorText, /ERR_ABORTED/);
  assert.equal(await page.getByRole("region", { name: "已定位的原消息" }).count(), 0);
  assert.equal(await page.getByText("已经加载的更早消息").count(), 0);
  assert.equal(await page.getByText("撤权后返回的旧页").count(), 0);
  assert.equal(browseWrites, 0);
  assert.equal(timelineReads, 0);
  // Initial navigation and the anchor's own metadata check stay separate from focus revalidation.
  assert.ok(conversationReads >= 1);
  assert.equal(new URL(page.url()).searchParams.get("message"), mid);
});

test("daily weather requires preview, confirms delivery and can be edited to weather only", async t => {
  let task;
  let writes = 0;
  const createKeys = [];
  const page = await context(t, (path, url, req) => {
    if (path === base && req.method() === "GET") return response({ can_schedule: true, daily_weather: 1, items: task ? [task] : [] });
    if (path === base + "/preview") throw new Error("Weather preview should stay local");
    if (path === base && req.method() === "POST") {
      writes++;
      const body = req.postDataJSON();
      assert.equal(body.kind, "web_search");
      assert.deepEqual(body.source, { query: "北京天气", weather: { city: "北京", activities: true, quiet_start: "22:00", quiet_end: "07:00" } });
      assert.deepEqual(body.schedule, { kind: "daily", local_time: "08:00", timezone: "Asia/Shanghai" });
      assert.deepEqual(body.delivery, { web: true, feishu: true });
      assert.equal(body.use_preferences, true);
      createKeys.push(req.headers()["idempotency-key"]);
      if (createKeys.length < 3) return { status: 503, json: { message: "临时连接失败" } };
      task = { ...body, id: "weather", status: "enabled", next_run_at: time };
      return response(task);
    }
    if (path === base + "/weather" && req.method() === "PATCH") {
      writes++;
      const body = req.postDataJSON();
      if (body.paused) task = { ...task, status: "paused" };
      else {
        assert.deepEqual(body.source.weather, { city: "北京", activities: false });
        assert.equal(body.use_preferences, false);
        task = { ...task, ...body };
      }
      return response(task);
    }
    if (path === base + "/weather/runs") return response({ items: [] });
  });
  await page.goto(origin);
  await page.getByRole("complementary", { name: "聊天侧栏" }).getByRole("link", { name: "定时任务", exact: true }).click();
  await pick(page, "每日天气").click();
  const dialog = form(page, "设置每日天气");
  await dialog.getByLabel("城市", { exact: true }).fill("北京");
  await dialog.getByLabel("本人飞书", { exact: true }).check();
  await dialog.getByLabel("静默时段", { exact: true }).check();
  await dialog.getByLabel("附带活动建议", { exact: true }).check();
  const preferences = dialog.getByLabel("活动建议可使用已确认的天气偏好");
  assert.equal(await preferences.isChecked(), false);
  await preferences.check();
  const clock = dialog.getByLabel("每天投递时间");
  await clock.fill("23:30");
  await pick(dialog, "预览计划").click();
  await dialog.getByRole("alert").getByText(/静默时段以外/).waitFor();
  await clock.fill("08:00");
  await pick(dialog, "预览计划").click();
  const preview = dialog.getByRole("region", { name: "每日天气预览" });
  await preview.getByText(/08:00.*Asia\/Shanghai.*本人飞书/).waitFor();
  await preview.getByText(/静默 22:00–07:00/).waitFor();
  await capture(page, "daily-weather");
  assert.equal(writes, 0);
  for (let retry = 0; retry < 2; retry++) {
    await pick(dialog, "确认创建").click();
    await dialog.getByRole("alert").getByText("临时连接失败").waitFor();
  }
  assert.match(createKeys[0], /^[0-9a-f-]{36}$/);
  assert.equal(createKeys[0], createKeys[1]);
  await dialog.getByLabel("名称", { exact: true }).fill("北京天气提醒");
  assert.equal(await pick(dialog, "确认创建").count(), 0);
  await pick(dialog, "预览计划").click();
  await pick(dialog, "确认创建").click();
  const details = page.getByRole("region", { name: "北京天气提醒" });
  await pick(details, "编辑").click();
  const edit = form(page, "编辑每日天气");
  assert.equal(await edit.getByLabel("本人飞书", { exact: true }).isChecked(), true);
  await edit.getByLabel("附带活动建议", { exact: true }).uncheck();
  await edit.getByLabel("静默时段", { exact: true }).uncheck();
  await pick(edit, "预览计划").click();
  await pick(edit, "保存修改").click();
  await details.getByText(/只发天气/).waitFor();
  await pick(details, "暂停").click();
  await pick(details, "恢复").waitFor();
  assert.equal(writes, 5);
  assert.notEqual(createKeys[0], createKeys[2]);
});

test("weather preferences require explicit consent and are revised or revoked using tagged memories", async t => {
  let city;
  const actions = [];
  const page = await context(t, (path, url, req) => {
    if (path === "/dialogue/skills") return response({ items: [], personal_advice: 1 });
    if (path === "/memories" && req.method() === "GET") return response({ items: city ? [city] : [] });
    if (path === "/memories/mem_city" && req.method() === "GET") return response({ record: city, text: city.text });
    if (path === "/memories" && req.method() === "POST") {
      const body = req.postDataJSON();
      assert.deepEqual(body, { kind: "preference", text: "北京", summary: "常用天气城市", tags: ["weather.city"] });
      city = { ...body, id: "mem_city", source_ref: "user:scheduled-test", updated_at: time };
      actions.push("create");
      return response(city);
    }
    if (path === "/memories/mem_city/revise") {
      assert.equal(req.postDataJSON().text, "London");
      assert.deepEqual(req.postDataJSON().tags, ["weather.city"]);
      city = { ...city, ...req.postDataJSON() };
      actions.push("revise");
      return response(city);
    }
    if (path === "/memories/mem_city/forget") {
      city = undefined;
      actions.push("forget");
      return response({});
    }
  });
  await page.goto(origin);
  await pick(page, "定时任务验收身份的个人设置").click();
  await pick(page, "记忆").click();
  await pick(page, "管理天气城市").click();
  const dialog = form(page, "常用天气城市");
  await dialog.getByRole("checkbox", { name: "允许用这个城市名公开查询天气" }).waitFor();
  const disclosure = await dialog.innerText();
  for (const service of ["Open-Meteo", "FreeSerp", "Tavily"]) assert.ok(disclosure.includes(service), service);
  assert.match(disclosure, /无需设备定位/);
  const input = dialog.getByLabel("城市", { exact: true });
  await input.fill("北京某某小区");
  assert.equal(await pick(dialog, "保存城市").isEnabled(), false);
  await dialog.getByLabel("允许用这个城市名公开查询天气").check();
  await pick(dialog, "保存城市").click();
  await dialog.getByRole("alert").getByText(/请填写城市名/).waitFor();
  assert.deepEqual(actions, []);
  await input.fill("北京");
  await pick(dialog, "保存城市").click();
  await dialog.waitFor({ state: "hidden" });
  await pick(page, "管理天气城市").click();
  await input.fill("London");
  await dialog.getByLabel("允许用这个城市名公开查询天气").check();
  await pick(dialog, "保存城市").click();
  await dialog.waitFor({ state: "hidden" });
  await pick(page, "管理天气城市").click();
  await input.waitFor();
  await capture(page, "weather-city");
  page.once("dialog", popup => popup.accept());
  await pick(dialog, "撤销授权").click();
  await dialog.waitFor({ state: "hidden" });
  assert.deepEqual(actions, ["create", "revise", "forget"]);
});

test("search feedback keeps emoji separate and saves only a confirmed scoped preference", async t => {
  const saves = [];
  const page = await context(t, (path, url, req) => {
    if (path === "/dialogue/skills") return response({ items: [], personal_advice: 1 });
    if (path.endsWith("/reaction")) return response({ reaction: req.postDataJSON().emoji, version: 1 });
    if (path === "/conversations/conv_ordinary/messages") return response({
      items: url.searchParams.has("after") ? [] : [
        { id: "user", kind: "user", text: "推荐周末的展览和相关工程读物", position: 1, version: 1, mode: "text" },
        { id: "reply:assistant", kind: "assistant", status: "succeeded", text: "可以从工程设计入手。", reply_to: "user", version: 1,
          position: 1, search_trace: { phase: "complete", queries: ["工程读物"], sources: [] } },
      ], after: "trace",
    });
    if (path === "/memories" && req.method() === "POST") {
      saves.push(req.postDataJSON());
      return response({ id: "saved" });
    }
  });
  await page.goto(origin + "/chat/conv_ordinary");
  await pick(page, "添加表情反应").click();
  await pick(page, "踩 不赞同").click();
  assert.deepEqual(saves, []);
  await pick(page, "调整建议").click();
  const dialog = form(page, "调整以后的建议");
  const scope = dialog.getByLabel("适用范围");
  assert.equal(await scope.inputValue(), "context");
  const themed = "以后推荐展览优先考虑地铁可达的地点";
  await dialog.getByRole("textbox", { name: "偏好", exact: true }).fill(themed);
  assert.deepEqual(saves, []);
  await pick(dialog, "确认保存偏好").click();
  await dialog.waitFor({ state: "hidden" });
  assert.deepEqual(saves, [{ kind: "preference", text: themed, summary: themed, tags: ["advice.context"] }]);
  await pick(page, "调整建议").click();
  await scope.selectOption("books");
  await pick(dialog, "选书优先工程实践").click();
  await dialog.getByLabel("偏好", { exact: true }).fill("优先推荐带练习的工程书");
  assert.equal(saves.length, 1);
  await capture(page, "advice-feedback");
  await pick(dialog, "确认保存偏好").click();
  await page.getByText("已保存，可在记忆摘要中编辑或移除。").waitFor();
  assert.deepEqual(saves[1], { kind: "preference", text: "优先推荐带练习的工程书", summary: "图书推荐偏好", tags: ["advice.books"] });
});

test("a daily weather request in chat opens a draft using the weather-specific availability", async t => {
  let weatherAllowed = true;
  const page = await context(t, (path, url, req) => {
    if (path === "/dialogue/skills") return response({ items: [], personal_advice: 1 });
    if (path === base && req.method() === "GET") {
      return response({ can_schedule: !weatherAllowed, daily_weather: 1, can_schedule_weather: weatherAllowed, items: [] });
    }
    assert.notEqual(path === base && req.method() === "POST", true);
    if (path === "/conversations/conv_ordinary/messages") return response({
      items: url.searchParams.has("after") ? [] : [
        { id: "weather-question", kind: "user", text: "每天给我天气", position: 1, version: 1, mode: "text" },
        { id: "weather-answer:assistant", kind: "assistant", text: "请选择要接收预报的城市。", status: "succeeded",
          reply_to: "weather-question", version: 1, position: 1 },
      ], after: "weather-chat",
    });
  });
  await page.goto(origin + "/chat/conv_ordinary");
  await pick(page, "订阅每日天气").click();
  const dialog = form(page, "设置每日天气");
  await dialog.getByLabel("城市", { exact: true }).fill("北京");
  await pick(dialog, "预览计划").click();
  await dialog.getByRole("region", { name: "每日天气预览" }).waitFor();
  await pick(dialog, "取消").click();
  await page.waitForURL(origin + "/scheduled");
  // The router can replace the URL before React removes the editor.
  await dialog.waitFor({ state: "detached" });
  assert.equal(await dialog.count(), 0);
  weatherAllowed = false;
  await page.goto(origin + "/chat/conv_ordinary");
  await pick(page, "订阅每日天气").click();
  await page.getByRole("status").getByText("当前环境无法创建每日天气。").waitFor();
  assert.equal(await pick(page, "每日天气").isEnabled(), false);
  assert.equal(await pick(page, "新建任务").isEnabled(), true);
});

test("web search briefings get separate explicit choices for rechecking and personal preferences", async t => {
  const spec = {
    kind: "web_search", name: "周末展览", source: { query: "上海周末展览" },
    schedule: weekly, instruction: "每周核对上海周末展览", delivery: { web: true, feishu: false }, model_profile_id: null,
  };
  let task;
  let supported = false;
  const writes = [];
  const page = await context(t, (path, url, req) => {
    if (path === base && req.method() === "GET") return response({
      can_schedule: true, ...(supported && { contextual_briefing: 1 }), items: task ? [task] : [],
    });
    if (path === base + "/preview") return response({ spec, needs_clarification: null });
    if (path === base && req.method() === "POST" || path === base + "/briefing" && req.method() === "PATCH") {
      const body = req.postDataJSON();
      writes.push(body);
      task = { ...body, id: "briefing", status: "enabled", next_run_at: time };
      return response(task);
    }
    if (path === base + "/briefing/runs") return response({ items: [] });
  });
  await page.goto(origin);
  const openTasks = () => page.getByRole("complementary", { name: "聊天侧栏" })
    .getByRole("link", { name: "定时任务", exact: true }).click();
  const openPreview = async () => {
    await pick(page, "新建任务").click();
    const dialog = form(page);
    await dialog.getByLabel("说明", { exact: true }).fill(spec.instruction);
    await pick(dialog, "理解说明").click();
    await dialog.getByRole("heading", { name: "任务计划" }).waitFor();
    return dialog;
  };
  await openTasks();
  let dialog = await openPreview();
  const toggleName = "每期重新核实并给建议";
  assert.equal(await dialog.getByLabel(toggleName, { exact: true }).count(), 0);
  await pick(dialog, "取消").click();
  supported = true;
  await page.goto(origin);
  await openTasks();
  dialog = await openPreview();
  const toggle = dialog.getByLabel(toggleName, { exact: true });
  assert.equal(await toggle.isChecked(), false);
  await toggle.check();
  const consentName = "允许用已确认的个人偏好筛选建议";
  const consent = dialog.getByLabel(consentName);
  assert.equal(await consent.isChecked(), false);
  await dialog.getByText(/不会发送给搜索引擎/).waitFor();
  await consent.check();
  await capture(page, "context-briefing");
  assert.deepEqual(writes, []);
  await pick(dialog, "创建任务").click();
  const details = page.getByRole("region", { name: spec.name });
  await details.getByText(/每期重新核实并给建议/).waitFor();
  await pick(details, "编辑").click();
  dialog = form(page, "编辑定时任务");
  assert.equal(await dialog.getByLabel(consentName).isChecked(), true);
  await dialog.getByLabel(toggleName, { exact: true }).uncheck();
  await pick(dialog, "保存修改").click();
  await dialog.waitFor({ state: "hidden" });
  assert.deepEqual(writes.map(({ source, use_preferences }) => [source, use_preferences]), [
    [{ query: "上海周末展览", briefing: true }, true],
    [{ query: "上海周末展览" }, false],
  ]);
});
