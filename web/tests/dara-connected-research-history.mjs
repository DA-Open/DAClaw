import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdir, readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5187";
const out = process.env.DARA_RESEARCH_EVIDENCE;
const pagePath = "/research/synthesis";
const base = "/research/runs";
const id = "research_" + "a".repeat(40);
const archivePath = base + "/" + id;
const bytes = Buffer.from('{"table":"归档数据行","answer":23}\n', "utf8");
const digest = createHash("sha256").update(bytes).digest("hex");
const detail = { id, created_at: "2026-12-10T16:19:00Z", label: "SQL 执行评测", producer: "sql_exec",
  status: "ready", mode: "training", style: "s3eval", n_rows: 1, columns: ["table", "answer"], preview: [{ table: "归档数据行", answer: 23 }],
  files: [{ file: "research.jsonl", format: "jsonl", n_rows: 1, sha256: digest }] };
const legacy = { at: 1796928000000, id: "synth-old", label: "本浏览器旧评测", mode: "training",
  result: { ok: true, mode: "training", style: "s3eval", n_rows: 1, evalDifficulty: "medium", files: [] } };
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
  if (out) await mkdir(out, { recursive: true });
});
after(async () => { await browser?.close(); });

test("research history follows the account, returns original frozen bytes, and does not regenerate legacy data", async t => {
  let stored = false;
  let generate = 0;
  let files = 0;
  async function makePage(user, hasLegacy = false, viewport = { width: 904, height: 881 }) {
    const ctx = await browser.newContext({ viewport, acceptDownloads: true });
    t.after(() => ctx.close());
    const page = await ctx.newPage();
    page.setDefaultTimeout(10000);
    await page.addInitScript(({ actor, hasLegacy, legacy }) => {
      localStorage.setItem("daclaw-locale", "zh");
      sessionStorage.setItem("daraos-harness-session", actor);
      if (hasLegacy) localStorage.setItem("daraos.research.history:" + actor, JSON.stringify([legacy]));
    }, { actor: user, hasLegacy, legacy });
    await page.route("**/api/harness/**", async route => {
      const request = route.request();
      const path = new URL(request.url()).pathname.replace("/api/harness", "");
      const account = request.headers().authorization?.split(" ")[1];
      if (path === "/auth/feishu/session") { await route.fulfill({ json: { enabled: true } }); return; }
      assert.equal(account, user);
      const known = {
        "/me/session": { account_id: account, login_method: "bearer" },
        "/me": { nickname: "科研验收账号", use_memory: true },
        "/conversations": { items: [] },
        "/conversations/dara": { id: "dara", title: "Dara", kind: "dara", pinned: false },
        "/projects": { items: [] },
        "/dialogue/skills": { items: [] },
      };
      if (known[path]) { await route.fulfill({ json: known[path] }); return; }
      if (path === base && request.method() === "POST" && account === "research-owner") {
        generate++;
        assert.deepEqual(request.postDataJSON(), { mode: "training", style: "s3eval", count: 20,
          formats: ["jsonl"], producer: "sql_exec", difficulty: "medium" });
        assert.ok(request.headers()["idempotency-key"]);
        stored = true;
        await route.fulfill({ json: detail });
      } else if (path === base && request.method() === "GET") {
        const { columns, preview, files, ...row } = detail;
        await route.fulfill({ json: { items: stored && account === "research-owner" ? [row] : [] } });
      } else if (stored && path === archivePath && account === "research-owner") {
        await route.fulfill({ json: detail });
      } else if (stored && path === archivePath + "/files/jsonl" && account === "research-owner") {
        files++;
        await route.fulfill({ body: bytes, headers: { "Content-Type": "application/octet-stream", "X-Content-Hash": "sha256:" + digest } });
      } else {
        assert.notEqual(path, "/research/sql-examples", "history must never regenerate historical input");
        assert.notEqual(path, "/research/export", "archive downloads must not re-encode");
        await route.fulfill({ status: 404, json: { message: "未找到" } });
      }
    });
    return page;
  }

  const first = await makePage("research-owner", true);
  await first.goto(origin + pagePath);
  await first.getByRole("button", { name: /SQL 执行评测/ }).click();
  await first.getByRole("button", { name: "开始合成", exact: true }).click();
  await first.getByText("账号历史已保存当次文件。").waitFor();
  assert.equal(generate, 1);
  assert.equal(await first.evaluate(() => JSON.parse(localStorage.getItem("daraos.research.history:research-owner")).length), 1);
  assert.equal(await first.evaluate(() => Object.values(localStorage).some(value => value.includes("归档数据行"))), false);
  const aPending = first.waitForEvent("download");
  await first.getByRole("button", { name: "JSONL", exact: true }).click();
  const a = await aPending;
  assert.equal(a.suggestedFilename(), "research.jsonl");
  assert.deepEqual(await readFile(await a.path()), bytes);

  const second = await makePage("research-owner");
  await second.goto(origin + pagePath);
  await second.getByRole("button", { name: /^历史/ }).click();
  const panel = second.getByRole("region", { name: "合成历史" });
  await panel.getByText("已归档", { exact: false }).waitFor();
  if (out) await second.screenshot({ path: out + "/research-account-history-904.png" });
  await panel.getByRole("button", { name: /SQL 执行评测/ }).click();
  await second.getByText("账号历史已保存当次文件。").waitFor();
  const bPending = second.waitForEvent("download");
  await second.getByRole("button", { name: "JSONL", exact: true }).click();
  const b = await bPending;
  assert.deepEqual(await readFile(await b.path()), bytes);
  assert.equal(generate, 1);
  assert.equal(files, 2);

  await first.getByRole("button", { name: /^历史/ }).click();
  const old = first.getByRole("region", { name: "合成历史" });
  await old.getByText("此浏览器的旧记录").waitFor();
  await old.getByRole("button", { name: /本浏览器旧评测/ }).click();
  await first.getByText("这个浏览器旧记录没有留存原始结果。", { exact: false }).waitFor();
  assert.equal(await first.getByRole("button", { name: "JSONL", exact: true }).count(), 0);
  assert.equal(generate, 1);

  const other = await makePage("research-other", false, { width: 390, height: 844 });
  await other.goto(origin + pagePath);
  await other.getByRole("button", { name: /^历史/ }).click();
  const unrelated = other.getByRole("region", { name: "合成历史" });
  await unrelated.getByText("暂无账号记录").waitFor();
  assert.equal(await unrelated.getByText("SQL 执行评测", { exact: true }).count(), 0);
  assert.equal(await unrelated.getByText("本浏览器旧评测", { exact: false }).count(), 0);
});
