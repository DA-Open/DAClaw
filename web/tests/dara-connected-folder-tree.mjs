import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { after, before, test } from "node:test";

const require = createRequire(process.env.DARA_PLAYWRIGHT_RESOLVE_FROM ?? import.meta.url);
const { chromium } = require("playwright-core");
const origin = process.env.DARA_WEB_ORIGIN ?? "http://127.0.0.1:5302";
const first = { id: "project_tree_first", name: "本机项目甲", pinned: false };
const second = { id: "project_tree_second", name: "本机项目乙", pinned: false };
const ordinary = { id: "project_ordinary", name: "既有项目", pinned: false };
const projects = [first, second, ordinary];
const folder = (name) => ({ name, kind: "directory", previewable: false, size_bytes: null });
const textFile = (name, size = 64) => ({ name, kind: "file", previewable: true, size_bytes: size });
const otherFile = (name, size = 32) => ({ name, kind: "file", previewable: false, size_bytes: size });
const btn = (where, name) => where.getByRole("button", { name, exact: true });
const literal = "<script>window.folderFixtureRan = true</script>\n# 原始文本";
const originalVersion = "abc012345678" + "b".repeat(52);
const updatedVersion = "def012345678" + "c".repeat(52);
const treeRegion = page => page.getByRole("region", { name: "本机文件夹", exact: true });
const previewRegion = tree => tree.getByRole("region", { name: "文件预览", exact: true });
const visible = locator => locator.waitFor({ state: "visible" });
const hidden = locator => locator.waitFor({ state: "hidden" });
const focus = page => page.evaluate(() => window.dispatchEvent(new Event("focus")));
let browser;

before(async () => { browser = await chromium.launch({ executablePath: process.env.DARA_CHROMIUM }); });
after(async () => { await browser?.close(); });

async function setup(t, { enabled = true, initial = "/", writeSupport = false, reveal = true, clock = false } = {}) {
  const context = await browser.newContext({ viewport: { width: 1130, height: 850 } });
  t.after(() => context.close());
  const page = await context.newPage();
  if (clock) await page.clock.install();
  page.setDefaultTimeout(7000);
  await page.addInitScript(() => {
    if (!sessionStorage.getItem("folder-tree-fixture")) {
      sessionStorage.setItem("folder-tree-fixture", "1");
      sessionStorage.setItem("daraos-harness-session", "synthetic-tree-owner");
    }
  });
  const observed = [];
  const state = {
    connected: false, auto: true, online: true, firstGate: "available",
    oldPage: true, conflict: false, document: literal, version: originalVersion, renamed: false, deleted: false, limited: false,
    delayed: undefined, writeExpires: null, rejectWrite: false, clockOffset: 0,
  };
  const session = () => ({
    status: state.connected && state.online ? "connected" : state.online ? "disconnected" : "unavailable",
    auto_connect: state.auto, verified_at: state.connected && state.online ? "2031-01-05T03:00:00Z" : null,
  });
  const gate = project => project === ordinary.id ? "unbound"
    : project === first.id && state.firstGate !== "available" ? state.firstGate
      : state.online && state.connected ? "available" : "disconnected";
  await page.route("**/api/harness/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/api\/harness/, "");
    const actor = request.headers().authorization;
    const owner = actor === "Bearer synthetic-tree-owner";
    const peer = actor === "Bearer synthetic-tree-peer";
    const method = request.method();
    const json = (data, status = 200) => route.fulfill({ json: data, status });
    if (path === "/auth/feishu/session" || path === "/me/browser-session") return json({ enabled: false, available: false });
    if (!owner && !peer) return json({ message: "需要登录" }, 401);
    if (path === "/me/session") return json({ account_id: owner ? "owner" : "peer", login_method: "bearer" });
    if (path === "/me") return json({ nickname: owner ? "合成目录甲" : "合成目录乙", use_memory: true });
    if (path === "/dialogue/skills") return json({ items: [], ...(owner && enabled ? { local_folder_tree: 1, local_session: 1 } : {}) });
    if (path === "/me/local-session") {
      if (method === "DELETE") {
        state.connected = false;
        state.auto = url.searchParams.get("reason") === "logout" && state.auto;
      }
      return json(session());
    }
    if (path === "/me/local-session/connect") {
      if (request.postDataJSON().explicit) state.auto = true;
      state.connected = state.auto && state.online;
      return json(session());
    }
    if (path === "/projects") return json({ items: owner ? projects : [ordinary] });
    if (path === "/conversations") return json({ items: [] });
    if (path === "/conversations/dara") return json({ id: "dara_1", title: "Dara", kind: "dara" });
    if (path === "/me/local-folder-projects/recent") {
      assert.ok(owner && enabled);
      observed.push({ method, path: "recent" });
      return json({ items: [{ ...first, alias: "甲目录", opened_at: "2031-01-05T03:00:00Z" }] });
    }
    const detail = /^\/projects\/([^/]+)(.*)$/.exec(path);
    if (!detail) return json({ message: "合成接口不存在" }, 404);
    const [, project, tail] = detail;
    if (tail === "") return json(projects.find(value => value.id === project));
    if (tail === "/sources") return json({ items: [] });
    if (!tail.startsWith("/local-folder")) return json({ message: "合成接口不存在" }, 404);
    assert.ok(owner && enabled);
    const relative = url.searchParams.get("path");
    const cursor = url.searchParams.get("cursor");
    const status = gate(project);
    observed.push({ method, project, path: tail, relative, cursor, body: request.postDataJSON() });
    if (tail === "/local-folder") return json({
      status, alias: project === ordinary.id ? null : project === first.id ? "甲目录" : "乙目录",
      ...(status === "available" ? { can_reveal: reveal, can_request_write: writeSupport } : {}),
    });
    if (status !== "available") return json({ message: "当前无法读取" }, 409);
    if (tail === "/local-folder/writes") {
      assert.equal(method, "GET");
      return json(writePermission());
    }
    if (tail === "/local-folder/writes/access") {
      assert.equal(method, "POST");
      assert.deepEqual(request.postDataJSON(), { confirm: true });
      state.writeExpires = new Date(Date.now() + state.clockOffset + 120000).toISOString();
      return json(writePermission());
    }
    if (tail === "/local-folder/writes/operations") {
      assert.equal(method, "POST");
      assert.equal(request.postDataJSON().confirm, true);
      assert.equal(request.postDataJSON().expected_version, originalVersion);
      const idempotency_key = request.headers()["idempotency-key"];
      assert.ok(idempotency_key);
      if (state.rejectWrite) return json({ idempotency_key, status: "conflict", reason: "source_changed" });
      return json({ idempotency_key, status: "applied", reason: null, path: request.postDataJSON().path });
    }
    if (tail.endsWith("/reveal")) {
      assert.equal(method, "POST");
      assert.deepEqual(request.postDataJSON(), {});
      assert.equal(url.search, "");
      return json({ opened: true });
    }
    if (tail.endsWith("/entries")) {
      assert.notEqual(relative, null);
      let entries, next_cursor = null, skipped = 0, limited = false;
      if (project === second.id) entries = [textFile("乙.txt")];
      else if (relative === "资料") {
        entries = state.deleted ? [otherFile("改名.bin")] : [textFile("日记.md"), otherFile(state.renamed ? "改名.bin" : "原件.bin")];
        if (state.renamed) entries.push(textFile("新增.txt"));
      } else if (state.limited) {
        entries = [];
        skipped = 2;
        limited = true;
      } else if (cursor) {
        assert.equal(cursor, "cursor-one");
        if (state.conflict) {
          state.oldPage = false;
          return json({ message: "目录已变化" }, 409);
        }
        entries = [otherFile("第二页.bin")];
      } else if (state.oldPage) {
        entries = [folder("资料"), otherFile("第一页旧条目.bin")];
        next_cursor = "cursor-one";
      } else entries = [folder("资料"), otherFile("刷新后的条目.bin")];
      return json({ path: relative, entries, next_cursor, skipped, limited });
    }
    if (tail.endsWith("/preview")) {
      if (state.delayed) {
        const { requested, release } = state.delayed;
        requested();
        await release;
        return json({ path: relative, text: "迟到的甲内容", version: "v-late", sha256: "a".repeat(64), size_bytes: 11 })
          .catch(() => {});
      }
      if (state.deleted) return json({ message: "文件已移动" }, 404);
      assert.equal(relative, "资料/日记.md");
      return json({ path: relative, text: state.document, version: state.version, sha256: "a".repeat(64), size_bytes: 64 });
    }
    return json({ message: "合成接口不存在" }, 404);
  });
  await page.goto(origin + initial);
  const sidebar = page.getByRole("complementary", { name: "聊天侧栏" });
  await visible(btn(sidebar, "合成目录甲的个人设置"));
  return { page, sidebar, state, observed };

  function writePermission() {
    const live = state.writeExpires && Date.parse(state.writeExpires) > Date.now() + state.clockOffset;
    return { enabled: true, permission: live ? "writable" : "read_only", expires_at: live ? state.writeExpires : null };
  }
}

const dialogFor = (page, project) => page.getByRole("dialog", { name: project.name + " · 项目数据", exact: true });

test("uses the project file entry, pages safely, and refreshes current directory and plain text", async t => {
  const { page, sidebar, state, observed } = await setup(t);
  await btn(sidebar, first.name).click();
  await btn(page, "项目文件").click();
  const tree = treeRegion(page);
  await visible(btn(tree, "资料"));
  await visible(tree.getByText("第一页旧条目.bin"));
  assert.equal(observed.filter(call => call.path?.endsWith("/preview")).length, 0);
  await btn(tree, "下一页").click();
  await visible(tree.getByText("第二页.bin"));
  await btn(tree, "刷新").click();
  await visible(btn(tree, "下一页"));
  state.conflict = true;
  await btn(tree, "下一页").click();
  await visible(tree.getByText("目录已变化，已重新从第一页读取。"));
  await visible(tree.getByText("刷新后的条目.bin"));
  assert.equal(await tree.getByText("第一页旧条目.bin").count(), 0);

  await btn(tree, "资料").click();
  await visible(btn(tree, "日记.md"));
  await visible(tree.getByText("原件.bin"));
  await btn(tree, "日记.md").click();
  const preview = previewRegion(tree);
  await visible(preview.getByText(/原始文本/));
  assert.equal(await preview.locator("pre").textContent(), literal);
  assert.equal(await page.evaluate(() => window.folderFixtureRan), undefined);
  const version = preview.getByLabel("文件版本 " + originalVersion);
  await visible(version);
  assert.equal(await version.textContent(), originalVersion.slice(0, 12));
  assert.equal(await version.getAttribute("title"), originalVersion);
  await page.setViewportSize({ width: 375, height: 800 });
  assert.equal(await preview.getByText("64 字节", { exact: true }).evaluate(node => getComputedStyle(node).whiteSpace), "nowrap");
  await page.setViewportSize({ width: 1130, height: 850 });
  if (process.env.DARA_TREE_SCREENSHOT) await page.screenshot({ path: process.env.DARA_TREE_SCREENSHOT });

  state.document = "外部编辑后的内容";
  state.version = updatedVersion;
  state.renamed = true;
  await focus(page);
  await visible(preview.getByText(state.document));
  await visible(preview.getByLabel("文件版本 " + updatedVersion));
  await visible(tree.getByText("改名.bin"));
  await visible(btn(tree, "新增.txt"));
  assert.equal(await tree.getByText("原件.bin").count(), 0);

  state.deleted = true;
  await focus(page);
  await visible(tree.getByRole("alert").getByText(/暂时无法预览该文件/));
  assert.equal(await preview.getByText("外部编辑后的内容").count(), 0);
  assert.equal(await btn(tree, "日记.md").count(), 0);
  await btn(tree, "上级").click();
  await visible(btn(tree, "资料"));
  await btn(tree, "在本机打开文件夹").click();
  await visible(tree.getByText("已请求在本机打开文件夹。"));
  assert.equal(observed.filter(call => call.path?.endsWith("/reveal")).length, 1);

  state.limited = true;
  await btn(tree, "刷新").click();
  await visible(tree.getByText("此目录有 2 个条目未展示。"));
  await visible(tree.getByText("此目录超出展示上限，列表可能不完整。"));
  assert.equal(await tree.getByText("此文件夹为空。").count(), 0);
  await page.reload();
  await page.waitForURL(origin + "/");
  await sidebar.getByRole("navigation", { name: "最近打开", exact: true }).getByRole("link", { name: first.name }).click();
  await visible(dialogFor(page, first));
  await visible(treeRegion(page).getByText("此目录有 2 个条目未展示。"));
});

test("clears a stale reply on project and account changes and reloads current availability", async t => {
  const { page, sidebar, state } = await setup(t, { initial: "/projects/" + first.id });
  let requested, finish;
  const started = new Promise(resolve => { requested = resolve; });
  state.delayed = { requested, release: new Promise(resolve => { finish = resolve; }) };
  let tree = treeRegion(page);
  await btn(tree, "资料").click();
  await btn(tree, "日记.md").click();
  await started;
  await btn(dialogFor(page, first), "关闭弹窗").click();
  await btn(sidebar, second.name).click();
  await btn(page, "项目文件").click();
  await visible(dialogFor(page, second));
  tree = treeRegion(page);
  await visible(btn(tree, "乙.txt"));
  finish();
  state.delayed = undefined;
  assert.equal(await tree.getByText("迟到的甲内容").count(), 0);

  state.online = false;
  state.connected = false;
  await focus(page);
  await visible(tree.getByText(/本机未连接/));
  await hidden(btn(tree, "乙.txt"));
  assert.equal(await btn(tree, "在本机打开文件夹").count(), 0);

  state.online = true;
  await btn(dialogFor(page, second), "关闭弹窗").click();
  await btn(sidebar, "合成目录甲的个人设置").click();
  const settings = page.getByRole("dialog", { name: "设置" });
  await btn(settings, "设备").click();
  await settings.getByRole("button", { name: /^(连接本机|重试连接)$/ }).click();
  await visible(settings.getByText("已连接", { exact: true }));
  await btn(settings, "关闭弹窗").click();
  await sidebar.getByRole("navigation", { name: "最近打开", exact: true }).getByRole("link", { name: first.name }).click();
  await btn(tree, "资料").click();
  await btn(tree, "日记.md").click();
  await visible(previewRegion(tree).getByText(/原始文本/));
  state.firstGate = "expired";
  await btn(tree, "刷新").click();
  await visible(tree.getByText(/授权已过期/));
  await hidden(previewRegion(tree));
  state.firstGate = "revoked";
  await btn(tree, "刷新").click();
  await visible(tree.getByText(/授权已撤销/));
  state.firstGate = "root_changed";
  await btn(tree, "刷新").click();
  await visible(tree.getByText(/原文件夹已变化/));
  await hidden(previewRegion(tree));

  await page.evaluate(() => sessionStorage.setItem("daraos-harness-session", "synthetic-tree-peer"));
  await page.goto(origin + "/projects/" + ordinary.id);
  await visible(btn(sidebar, "合成目录乙的个人设置"));
  await visible(dialogFor(page, ordinary).getByText("项目中暂无数据表。"));
  assert.equal(await tree.count(), 0);
  assert.equal(await sidebar.getByRole("navigation", { name: "最近打开" }).count(), 0);
});

test("preserves ordinary project data without F2 or an F1 root", async t => {
  const old = await setup(t, { enabled: false, initial: "/projects/" + ordinary.id });
  await visible(dialogFor(old.page, ordinary).getByText("项目中暂无数据表。"));
  await visible(dialogFor(old.page, ordinary).getByText(/普通网页可以上传服务器副本/));
  await visible(dialogFor(old.page, ordinary).getByText("上传数据表", { exact: true }));
  assert.equal(await btn(old.page, "启用本机编辑").count(), 0);
  assert.equal(await btn(old.page, "另存到当前项目").count(), 0);
  assert.equal(await treeRegion(old.page).count(), 0);
  assert.equal(old.observed.length, 0);

  const scoped = await setup(t, { initial: "/projects/" + ordinary.id });
  await visible(dialogFor(scoped.page, ordinary).getByText("项目中暂无数据表。"));
  await scoped.page.waitForFunction(() => performance.getEntriesByType("resource").some(({name}) =>
    name.endsWith("/projects/project_ordinary/local-folder")));
  await hidden(treeRegion(scoped.page));
  assert.equal(scoped.observed.filter(call => call.path?.endsWith("/entries")).length, 0);
});

test("describes read-only platforms and requires live temporary access plus a separate write confirmation", async t => {
  const start = "/projects/" + first.id;
  const readonly = await setup(t, { initial: start, reveal: false });
  const readonlyTree = treeRegion(readonly.page);
  await visible(readonlyTree.getByText(/当前不支持写入/));
  assert.equal(await btn(readonlyTree, "在本机打开文件夹").count(), 0);
  assert.equal(await btn(readonlyTree, "启用本机编辑").count(), 0);
  await btn(readonlyTree, "资料").click();
  await btn(readonlyTree, "日记.md").click();
  await visible(previewRegion(readonlyTree).getByText(/原始文本/));
  assert.equal(readonly.observed.some(call => call.path?.startsWith("/local-folder/writes")), false);

  const { page, sidebar, state, observed } = await setup(t, { initial: start, writeSupport: true, clock: true });
  const tree = treeRegion(page);
  const writes = suffix => observed.filter(call => call.method === "POST" && call.path === "/local-folder/writes/" + suffix);
  await visible(tree.getByText("当前为只读。"));
  assert.equal(await btn(tree, "编辑文本").count(), 0);
  await btn(tree, "启用本机编辑").click();
  assert.equal(writes("access").length, 0);
  await btn(tree, "确认启用").click();
  await visible(tree.getByText(/本机写权限至/));
  assert.equal(writes("access").length, 1);
  await btn(tree, "资料").click();
  await btn(tree, "日记.md").click();
  await btn(tree, "编辑文本").click();
  await tree.getByLabel("草稿内容").fill("更正原件但仍待确认");
  await btn(tree, "核对保存").click();
  assert.equal(writes("operations").length, 0);
  state.clockOffset = 121000;
  await page.clock.fastForward(state.clockOffset);
  assert.equal(await btn(tree, "确认执行").isEnabled(), false);
  assert.equal(writes("operations").length, 0);
  await btn(tree, "启用本机编辑").click();
  await btn(tree, "确认启用").click();
  state.rejectWrite = true;
  await btn(tree, "确认执行").click();
  await visible(tree.getByRole("alert").getByText(/变化/));
  assert.equal(writes("operations").length, 1);
  assert.equal(await tree.getByText(/已在本机核实/).count(), 0);
  state.firstGate = "revoked";
  await focus(page);
  await visible(tree.getByText(/授权已撤销/));
  await hidden(previewRegion(tree));
  await hidden(btn(tree, "启用本机编辑"));
  await btn(dialogFor(page, first), "关闭弹窗").click();
  await btn(sidebar, ordinary.name).click();
  await btn(page, "项目文件").click();
  await visible(dialogFor(page, ordinary).getByText("项目中暂无数据表。"));
  await hidden(treeRegion(page));
  assert.equal(writes("operations").length, 1);
});

test("keeps a text-file quote local, and offers a new-file copy only in the authorized project", async t => {
  const quote = { name: "业务注记.md", mimeType: "text/markdown", buffer: Buffer.from("这段文字先在本机预览。") };
  const noBridge = await setup(t, { enabled: false });
  await btn(noBridge.sidebar, ordinary.name).click();
  await noBridge.page.getByLabel("选择引用文本文件").setInputFiles(quote);
  await visible(noBridge.page.getByText("业务注记.md"));
  assert.equal(await btn(noBridge.page, "另存到当前项目").count(), 0);

  const { page, sidebar, observed } = await setup(t, { writeSupport: true });
  await btn(sidebar, first.name).click();
  await page.getByLabel("选择引用文本文件").setInputFiles(quote);
  await btn(page, "另存到当前项目").click();
  const save = page.getByRole("dialog", { name: "将文本另存到当前项目" });
  await visible(save.getByText(/当前为只读/));
  assert.equal(await btn(save, "核对新建").isEnabled(), false);
  await btn(save, "启用本机编辑").click();
  await btn(save, "确认启用").click();
  await save.getByLabel("文件名").fill("另存的新文件.md");
  await btn(save, "核对新建").click();
  assert.equal(observed.some(call => call.path === "/local-folder/writes/operations"), false);
  await btn(save, "关闭弹窗").click();
  await visible(page.getByText("业务注记.md"));
  await btn(sidebar, ordinary.name).click();
  await hidden(page.getByText("业务注记.md"));
  await page.getByLabel("选择引用文本文件").setInputFiles(quote);
  await visible(page.getByText("业务注记.md"));
  assert.equal(await btn(page, "另存到当前项目").count(), 0);
  assert.equal(observed.some(call => call.project === ordinary.id && call.path?.startsWith("/local-folder/writes")), false);
});
