import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdir } from "node:fs/promises";
import { createRequire } from "node:module";
import { join } from "node:path";
import process from "node:process";
import { after, before, test } from "node:test";

const { chromium } = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url)("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const evidence = process.env.DARA_TRACE_EVIDENCE;
const report = "https://source.example.invalid/report";
const answer = "**周末开放**，周六、周日均可到馆。详见[开放安排](" + report + ")。";
const conversation = { id: "trace-chat", title: "图书馆开放安排", kind: "ordinary", pinned: false };
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(async () => browser?.close());

async function fixture(t, initial = "searching", { narrow = false, history = false, truncated = false } = {}) {
  const context = await browser.newContext({ viewport: narrow ? { width: 390, height: 800 } : { width: 980, height: 820 } });
  t.after(() => context.close());
  await context.addInitScript(dark => {
    sessionStorage.setItem("daraos-harness-session", "trace-synthetic");
    localStorage.setItem("daraos-harness-theme:trace-owner", dark ? "dark" : "light");
  }, narrow);
  const fullPath = "/conversations/trace-chat/messages/a:assistant/artifacts/art_trace/view";
  let fullReads = 0;
  let stage = initial;
  const visits = [];
  await context.route(/^https:\/\//, route => {
    if (route.request().url() !== report) return route.abort();
    visits.push(route.request().headers().referer);
    return route.fulfill({ contentType: "text/plain", body: "Synthetic source" });
  });
  await context.route("**/api/harness/**", route => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace("/api/harness", "");
    if (path === fullPath) {
      fullReads++;
      const body = answer + "\n\n[查阅原文](" + report + ") [非公开地址](/other) [旧地址](http://example.invalid)";
      return route.fulfill({
        contentType: "text/plain; charset=utf-8", body,
        headers: { "X-Content-Hash": "sha256:" + createHash("sha256").update(body).digest("hex") },
      });
    }
    const terminal = ["complete", "failed", "cancelled"].includes(stage);
    const sources = [
      { url: report, title: "图书馆本周开放安排", status: "read" },
      { url: report + "/hours", title: "各阅览室开放时间", status: stage === "reading" ? "reading" : "read" },
      { url: "https://news.example.invalid/post", title: "校园服务指南", status: "found" },
      { url: "https://news.example.invalid/archive", title: "往期公告", status: "snapshot" },
      ...["http://example.invalid", "/local", "https://user@example.invalid", "javascript:void(0)"]
        .map(url => ({ url, title: "无效来源", status: "read" })),
    ];
    const user = { id: "q", kind: "user", position: 1, version: 1, text: "这周末图书馆开门吗？", mode: "text" };
    const reply = {
      preview_truncated: truncated, full_text_url: truncated ? fullPath : undefined,
      id: "a:assistant", reply_to: user.id, position: 1, version: 2, kind: "assistant", task_id: "task",
      status: stage === "complete" ? "succeeded" : terminal ? stage : "running",
      text: stage === "complete" ? answer : "未完成草稿",
      progress: { status: "running", label: "不应重复出现" },
      search_trace: {
        phase: stage === "cancelled" ? "reading" : stage, queries: ["图书馆周末开放时间", "本周到馆须知"],
        sources: stage === "searching" ? [] : sources,
      },
    };
    const earlier = history ? [{ ...user, id: "first", position: 0, text: "较早的对话内容。\n".repeat(60) }] : [];
    const cursor = url.searchParams.get("after");
    const records = {
      "/me/session": { account_id: "trace-owner" }, "/me": { nickname: "合成账号" },
      "/conversations": { items: [conversation] }, "/conversations/trace-chat": conversation,
      "/conversations/dara": { id: "dara-1", title: "Dara", kind: "dara", pinned: false },
      "/projects": { items: [] }, "/dialogue/skills": { items: [], dialogue_recovery: 1 },
      "/conversations/trace-chat/messages": {
        items: cursor === stage ? [] : cursor ? [reply] : [...earlier, user, reply], after: stage,
      },
    };
    return route.fulfill(records[path] ? { json: records[path] } : { status: 404, json: {} });
  });
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  await page.goto(origin + "/chat/trace-chat");
  const trace = page.getByRole("region", { name: "网页搜索过程" });
  await trace.waitFor();
  return { page, trace, visits, fullReads: () => fullReads, advance: next => { stage = next; } };
}

async function openReference(page, link) {
  assert.equal(await link.getAttribute("href"), report);
  assert.equal(await link.getAttribute("target"), "_blank");
  assert.equal(await link.getAttribute("rel"), "noopener noreferrer");
  assert.equal(await link.getAttribute("referrerpolicy"), "no-referrer");
  const [popup] = await Promise.all([page.waitForEvent("popup"), link.click()]);
  await popup.waitForURL(report);
  assert.equal(await popup.evaluate(() => window.opener === null), true);
  await popup.close();
}

test("timeline updates one in-flight reply, collapses at completion and opens HTTPS references", async t => {
  const { page, trace, advance, visits } = await fixture(t);
  const toggle = trace.locator("button[aria-expanded]");
  await trace.getByText("正在搜索").waitFor();
  assert.equal(await toggle.getAttribute("aria-expanded"), "true");
  assert.doesNotMatch(await page.locator(".dara-thread").innerText(), /未完成草稿|不应重复出现|查看进度与依据/);
  advance("reading");
  await trace.getByText("正在读取网页", { exact: false }).waitFor();
  await trace.getByText("已找到 2 个网站").waitFor();
  await trace.getByText("已读取 1 个页面").waitFor();
  assert.equal(await trace.getByRole("link").count(), 4);
  assert.doesNotMatch(await trace.innerText(), /无效来源/);
  assert.deepEqual(visits, []);
  if (evidence) await page.screenshot({ path: join(evidence, "reading.png") });
  await openReference(page, trace.getByRole("link", { name: /图书馆本周开放安排/ }));
  advance("summarizing");
  await trace.getByText(/正在整理依据/).waitFor();
  await trace.getByText("已读取 2 个页面").waitFor();
  assert.equal(await page.locator(".dara-answer-markdown").count(), 0);
  advance("complete");
  await page.locator(".dara-answer-markdown strong").waitFor();
  assert.equal(await toggle.getAttribute("aria-expanded"), "false");
  assert.equal(await toggle.innerText(), "查看搜索过程 · 4 个来源");
  assert.equal(await page.locator(".dara-answer-markdown a").count(), 1);
  assert.doesNotMatch(await page.locator(".dara-thread").innerText(), /查看进度与依据|任务详情|未完成草稿/);
  if (evidence) await page.screenshot({ path: join(evidence, "complete.png") });
  await openReference(page, page.getByRole("link", { name: "开放安排", exact: true }));
  assert.deepEqual(visits, [undefined, undefined]);
  await toggle.press("Enter");
  await trace.getByText("仅摘要").waitFor();
  await trace.getByText("快照").waitFor();
  assert.equal(await trace.getByRole("link").count(), 4);
});

test("a historic search reopens in a narrow dark chat without horizontal overflow", async t => {
  const { page, trace } = await fixture(t, "complete", { narrow: true });
  await trace.getByRole("button", { name: /查看搜索过程/ }).click();
  await page.locator(".dara-answer-markdown strong").waitFor();
  await trace.getByText("仅摘要").waitFor();
  assert.equal(await trace.evaluate(el => el.scrollWidth <= el.clientWidth), true);
  if (evidence) await page.screenshot({ path: join(evidence, "dark-mobile.png") });
});

test("failed search retains retry and cancelled search does not expose drafts", async t => {
  const { page, advance, trace } = await fixture(t, "failed");
  await page.getByRole("button", { name: "重试", exact: true }).waitFor();
  await trace.getByText(/搜索未完成/).waitFor();
  assert.doesNotMatch(await page.locator(".dara-thread").innerText(), /未完成草稿/);
  advance("cancelled");
  await trace.getByText(/搜索已停止/).waitFor();
  assert.doesNotMatch(await page.locator(".dara-thread").innerText(), /未完成草稿|正在读取/);
});

test("opening a long answer loads its verified body on demand and retains the citation policy", async t => {
  const { page, fullReads, visits } = await fixture(t, "complete", { truncated: true });
  const button = page.getByRole("button", { name: "完整正文", exact: true });
  await button.waitFor();
  assert.equal(fullReads(), 0);
  await button.click();
  const dialog = page.getByRole("dialog", { name: "完整正文" });
  await dialog.getByText("非公开地址").waitFor();
  assert.equal(await dialog.getByRole("link").count(), 2);
  await openReference(page, dialog.getByRole("link", { name: "查阅原文" }));
  assert.equal(fullReads(), 1);
  assert.deepEqual(visits, [undefined]);
});

test("reading older turns and manually folding a running search survive incremental updates", async t => {
  const { page, trace, advance } = await fixture(t, "reading", { history: true });
  await trace.getByRole("button", { name: /正在读取网页/ }).click();
  const log = page.locator(".dara-log").filter({ has: trace });
  await log.evaluate(el => { el.scrollTop = 80; });
  await page.waitForFunction(() => document.querySelector(".dara-log:has(.dara-search-trace)").scrollTop === 80);
  advance("summarizing");
  await trace.getByText(/正在整理依据/).waitFor();
  assert.equal(await trace.locator("button[aria-expanded]").getAttribute("aria-expanded"), "false");
  advance("complete");
  await page.locator(".dara-answer-markdown strong").waitFor();
  assert.equal(await log.evaluate(el => el.scrollTop), 80);
});
