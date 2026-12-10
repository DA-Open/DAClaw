import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdir } from "node:fs/promises";
import { createRequire } from "node:module";
import { join } from "node:path";
import process from "node:process";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const evidence = process.env.DARA_MARKDOWN_EVIDENCE;
const token = "markdown-browser-fixture";
const flow = "mermaid\nflowchart LR\n  A[输入] --> B[输出中间结果] --> C[结论]";
const sequence = "mermaid\nsequenceDiagram\n  participant User\n  participant Dara\n  User->>Dara: 分析\n  Dara-->>User: 完成";
const markdown = [
  "**合计** 48，接下来是说明。",
  "- 第一项\n- 第二项",
  "| 地区 | 数量 |\n| --- | ---: |\n| 华东 | 48 |",
  "```text\none very long line " + "code ".repeat(25) + "\n```",
  "[本地资料](/markdown-local) · [外部参考](https://markdown-fixture.invalid/reference)",
  "![远程合成图](https://markdown-fixture.invalid/picture.svg)",
  "<span data-raw-markup=\"true\">普通文字</span>",
].join("\n\n");

let browser;
before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (evidence) await mkdir(evidence, { recursive: true });
});
after(async () => browser?.close());

async function fixture(t, { slug, dark = false, narrow = false, stalled = false, blocked = false }) {
  const mode = slug === "analysis-chat" ? "analysis" : "text";
  const id = slug === "dara" ? "dara-permanent" : slug;
  const conversation = { id, title: slug === "dara" ? "Dara" : "合成测试会话", kind: slug === "dara" ? "dara" : "ordinary", pinned: false };
  const user = { id: "fixture-question", position: 1, version: 1, kind: "user", mode, text: "整理合成材料" };
  const fullText = "/conversations/" + id + "/messages/fixture-answer:assistant/artifacts/art_fixture/view";
  const unsupported = "mermaid\n%%{init: {\"theme\": \"dark\"}}%%\nflowchart LR\n  A --> B";
  const reply = {
    id: "fixture-answer:assistant", position: 1, version: 1, kind: "assistant", status: "succeeded", reply_to: user.id,
    text: stalled || blocked ? "```" + (blocked ? unsupported : flow) + "\n```" : markdown + (slug === "analysis-chat" ? "" :
      "\n\n```" + (slug === "dara" ? sequence : flow) + "\n```"),
    preview_truncated: mode === "analysis",
    full_text_url: mode === "analysis" ? fullText : undefined,
  };
  const full = markdown + "\n\n**完整版合成段落**";
  const context = await browser.newContext({
    viewport: narrow ? { width: 375, height: 844 } : { width: 904, height: 881 },
    permissions: ["clipboard-read", "clipboard-write"],
  });
  t.after(() => context.close());
  await context.addInitScript(({ dark, token, stalled }) => {
    sessionStorage.setItem("daraos-harness-session", token);
    localStorage.setItem("daraos-harness-theme:markdown-owner", dark ? "dark" : "light");
    if (stalled) {
      window.Worker = class {
        postMessage() {}
        terminate() { window.mermaidFixtureTerminated = true; }
      };
    }
  }, { dark, token, stalled });
  let remote = 0, localLink = 0, fullReads = 0;
  await context.route(/^https:\/\/(?:markdown-fixture\.invalid|fonts\.googleapis\.com|fonts\.gstatic\.com)\//, route => {
    remote++;
    return route.abort();
  });
  await context.route("**/markdown-local", route => {
    localLink++;
    return route.fulfill({ contentType: "text/plain; charset=utf-8", body: "手动点击的合成页面" });
  });
  await context.route("**/api/harness/**", route => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace("/api/harness", "");
    if (path === fullText) {
      fullReads++;
      return route.fulfill({
        contentType: "text/plain; charset=utf-8",
        headers: { "X-Content-Hash": "sha256:" + createHash("sha256").update(full).digest("hex") },
        body: full,
      });
    }
    if (path.endsWith("/artifacts")) return route.fulfill({ json: { items: [] } });
    const records = {
      "/me/session": { account_id: "markdown-owner" }, "/me": { nickname: "合成身份" },
      "/conversations": { items: [conversation] },
      "/conversations/dara": slug === "dara" ? conversation : { id: "dara-permanent", title: "Dara", kind: "dara", pinned: false },
      ["/conversations/" + id]: conversation,
      ["/conversations/" + id + "/messages"]: { items: url.searchParams.has("after") ? [] : [user, reply], after: "fixture-cursor" },
      "/projects": { items: [] }, "/dialogue/skills": { items: [] },
    };
    return route.fulfill(records[path] ? { json: records[path] } : { status: 404, json: {} });
  });
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  await page.goto(origin + "/chat/" + slug);
  return { page, context, reply, full, counts: () => ({ remote, localLink, fullReads }) };
}

for (const slug of ["ordinary-chat", "dara", "analysis-chat"]) {
  test(slug + " renders safe Markdown and retains copyable projected source", async t => {
    const dark = slug === "dara";
    const { page, reply, full, counts } = await fixture(t, { slug, dark, narrow: dark });
    const answer = page.locator(".dara-answer-markdown");
    await answer.getByText("合计", { exact: true }).waitFor();
    assert.equal(await answer.locator("strong").textContent(), "合计");
    assert.equal(await answer.locator("strong").evaluate(node => getComputedStyle(node).display), "inline");
    await answer.getByRole("listitem").getByText("第一项").waitFor();
    await answer.getByRole("table").getByRole("cell", { name: "48" }).waitFor();
    await answer.locator("pre code.language-text").getByText("one very long line", { exact: false }).waitFor();
    assert.equal(await answer.locator("[data-raw-markup]").count(), 0);
    await answer.getByText("[图片：远程合成图]", { exact: true }).waitFor();
    assert.equal(await answer.getByRole("link", { name: "外部参考" }).getAttribute("rel"), "noopener noreferrer");
    assert.equal(counts().remote, 0);

    if (slug !== "analysis-chat") {
      const image = answer.getByRole("img", { name: "Mermaid 图表" });
      await answer.locator(".dara-mermaid-preview").scrollIntoViewIfNeeded();
      await image.waitFor();
      await page.waitForFunction(() => {
        const diagram = document.querySelector(".dara-mermaid-preview img");
        return diagram?.complete && diagram.naturalWidth > 10 && diagram.naturalHeight > 10;
      });
      assert.match(await image.getAttribute("src"), /^blob:/);
      assert.equal(await answer.locator("svg").count(), 0);
    } else {
      assert.equal(await page.getByRole("button", { name: "任务详情" }).count(), 0);
    }
    const board = await answer.evaluate(node => ({
      width: document.documentElement.scrollWidth,
      viewport: window.innerWidth,
      answer: node.getBoundingClientRect().width,
      theme: node.closest("[data-theme]")?.dataset.theme,
    }));
    assert.equal(board.theme, dark ? "dark" : "light");
    assert.ok(board.width <= board.viewport && board.answer <= board.viewport);
    if (evidence) await page.screenshot({ path: join(evidence, slug + ".png") });

    await page.getByRole("button", { name: "复制回复 Markdown" }).click();
    await page.getByRole("status").getByText("已复制", { exact: true }).waitFor();
    assert.equal((await page.evaluate(() => navigator.clipboard.readText())).replace(/\r\n/g, "\n"),
      slug === "analysis-chat" ? full : reply.text);
    assert.equal(counts().fullReads, slug === "analysis-chat" ? 1 : 0);

    await Promise.all([page.waitForURL("**/markdown-local"), answer.getByRole("link", { name: "本地资料" }).click()]);
    await page.getByText("手动点击的合成页面").waitFor();
    assert.equal(counts().localLink, 1);
    assert.equal(counts().remote, 0);
  });
}

test("Mermaid timeout ends its worker and keeps source readable", async t => {
  const { page } = await fixture(t, { slug: "ordinary-chat", stalled: true });
  await page.getByText("图表渲染超时，已保留 Mermaid 源码。").waitFor();
  assert.equal(await page.evaluate(() => window.mermaidFixtureTerminated), true);
  await page.getByLabel("Mermaid 源码").getByText("A[输入]", { exact: false }).waitFor();
  assert.equal(await page.getByRole("img", { name: "Mermaid 图表" }).count(), 0);
});

test("Mermaid configuration keeps source readable without starting a worker", async t => {
  const { page } = await fixture(t, { slug: "ordinary-chat", stalled: true, blocked: true });
  await page.getByText("此图表未启用预览，已保留 Mermaid 源码。").waitFor();
  await page.getByLabel("Mermaid 源码").getByText("theme", { exact: false }).waitFor();
  assert.equal(await page.evaluate(() => window.mermaidFixtureTerminated), undefined);
  assert.equal(await page.getByRole("img", { name: "Mermaid 图表" }).count(), 0);
});

test("clipboard failure remains local and the same Markdown copy action can retry", async t => {
  const { page, full } = await fixture(t, { slug: "analysis-chat" });
  await page.locator(".dara-answer-markdown").getByText("合计", { exact: true }).waitFor();
  await page.evaluate(() => {
    Object.defineProperty(navigator.clipboard, "writeText", {
      configurable: true, value: () => Promise.reject(new Error("fixture clipboard unavailable")),
    });
  });
  const copy = page.getByRole("button", { name: "复制回复 Markdown" });
  await copy.click();
  await page.getByText("复制失败，可重试").waitFor();
  await page.evaluate(() => Reflect.deleteProperty(navigator.clipboard, "writeText"));
  await copy.click();
  await page.getByRole("status").getByText("已复制", { exact: true }).waitFor();
  assert.equal((await page.evaluate(() => navigator.clipboard.readText())).replace(/\r\n/g, "\n"), full);
});
