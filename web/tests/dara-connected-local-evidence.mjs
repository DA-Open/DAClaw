import assert from "node:assert/strict";
import { readFile, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";

const { chromium } = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url)("playwright-core");
const stdin = [];
for await (const chunk of process.stdin) stdin.push(chunk);
const config = JSON.parse(Buffer.concat(stdin).toString("utf8"));
const browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(15000);
  const submissions = [];
  const devicePaths = [];
  await page.addInitScript(token => sessionStorage.setItem("daraos-harness-session", token), config.token);
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/harness/device/")) devicePaths.push(path);
    if (request.method() === "POST" && path.includes("/local-folder/evidence") && path.endsWith("/submit")) {
      submissions.push(request.postDataJSON());
    }
  });
  await page.goto(config.origin + "/chat/" + config.conversation);
  const editor = page.getByRole("textbox", { name: "消息", exact: true });
  await editor.fill(config.question);
  const choose = page.getByRole("button", { name: "选本机资料提问" });
  await choose.click();
  let dialog = page.getByRole("dialog", { name: "选择用于本次提问的本机资料" });
  await dialog.getByRole("button", { name: "搜索本机资料", exact: true }).click();
  await dialog.getByRole("checkbox", { name: "东区/记录.md" }).check();
  await dialog.getByText(/第 1 行.*HEARTBATCH 东区 E-45/).waitFor();
  assert.equal(submissions.length, 0);
  await dialog.getByRole("button", { name: "关闭弹窗" }).click();
  assert.equal(submissions.length, 0);
  await choose.click();
  dialog = page.getByRole("dialog", { name: "选择用于本次提问的本机资料" });
  await dialog.getByRole("button", { name: "搜索本机资料", exact: true }).click();
  await dialog.getByRole("checkbox", { name: "东区/记录.md" }).check();
  const original = await readFile(config.fixtureFile);
  await writeFile(config.fixtureFile, Buffer.concat([original, Buffer.from("changed after preview")]));
  await dialog.getByRole("button", { name: "确认发送所选完整文件" }).click();
  await dialog.getByRole("alert").filter({ hasText: /文件版本.*已变化/ }).waitFor();
  assert.equal(await dialog.getByRole("checkbox").count(), 0);
  await writeFile(config.fixtureFile, original);
  await dialog.getByRole("button", { name: "重新搜索本机资料", exact: true }).click();
  for (const path of ["东区/记录.md", "西区/记录.md"]) {
    await dialog.getByRole("checkbox", { name: path }).check();
  }
  await dialog.getByRole("button", { name: "确认发送所选完整文件" }).click();
  await page.getByText(config.pagedAnswer, { exact: true }).waitFor();
  await page.getByText("资料出处 · 2 份", { exact: true }).click();
  await page.getByText("东区/记录.md", { exact: true }).waitFor();
  assert.equal(submissions.length, 2);
  assert.equal(submissions[1].sources.length, 2);
  assert.ok(submissions[1].sources.every(item => /^[a-f0-9]{64}$/.test(item.file_sha256) && !item.text && !item.content_base64));
  await page.getByRole("button", { name: "本机目录留题" }).click();
  const bindings = page.getByRole("dialog", { name: "为本机目录留题" });
  await bindings.getByRole("radio", { name: new RegExp(config.directoryName) }).check();
  await bindings.getByRole("button", { name: "使用此目录" }).click();
  await editor.fill(config.waitQuestion);
  await page.getByRole("button", { name: "发送", exact: true }).click();
  const progress = page.getByRole("region", { name: "本机留题进度" });
  await progress.getByText("等待设备确认", { exact: true }).waitFor();
  await progress.getByRole("button", { name: "在本机继续留题" }).click();
  const wait = page.getByRole("dialog", { name: "在本机继续原留题" });
  await wait.getByRole("button", { name: "预览本机摘录" }).click();
  await wait.getByText(config.waitQuestion, { exact: true }).waitFor();
  await wait.getByText("HEARTBATCH 西区 W-57", { exact: true }).waitFor();
  assert.equal(submissions.length, 2);
  await wait.getByRole("button", { name: "确认提交这些摘录" }).click();
  await page.getByText(config.waitAnswer, { exact: true }).waitFor();
  await progress.getByText("设备已提交到原会话", { exact: true }).waitFor();
  assert.equal(page.url(), config.origin + "/chat/" + config.conversation);
  assert.equal(submissions.length, 3);
  assert.deepEqual(Object.keys(submissions[2]).sort(), ["approval", "confirm", "conversation_id"]);
  assert.deepEqual(devicePaths, []);
  if (process.env.DARA_W1_SCREENSHOT) await page.screenshot({ path: process.env.DARA_W1_SCREENSHOT });
  process.stdout.write(JSON.stringify({ confirmation_posts: submissions.length, verified_turns: 2, original_conversation: true }));
} finally {
  await browser.close();
}
