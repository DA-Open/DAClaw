import assert from "node:assert/strict";
import { test } from "node:test";
import { base, benchmarks, board, inspect, openSetup, origin, pickData, plan, preview, resource, row, screenshot } from "./researchWorkbenchFixture.mjs";

test("desktop defaults to the active profile and previews a separate model and effort without starting", async t => {
  const models = [{ id: "first", source: "account", name: "日常", model: "demo-a" },
    { id: "second", source: "account", name: "实验", model: "demo-b" }];
  const { page, calls } = await preview(t, { desktop: true, handle: ({ path, body }) => {
    if (path !== resource) return;
    if (!body) return { json: board({ models, default_profile: "second" }) };
    if (body.action === "inspect") return { json: inspect(body.suite, body.dataset_ref) };
    if (body.action === "prepare") return { json: { ...plan(body), model: "demo-a", effort: body.effort, profile_id: body.profile_id } };
  } });
  await page.goto(origin + base + "/formal");
  const setup = await openSetup(page);
  await setup.getByRole("combobox", { name: "基准" }).selectOption("tables");
  const choice = setup.getByRole("combobox", { name: "评测模型" });
  assert.equal(await choice.inputValue(), "second");
  await choice.selectOption("first");
  await setup.getByRole("combobox", { name: "推理强度" }).selectOption("medium");
  await pickData(page, setup);
  await setup.getByRole("button", { name: "查看运行确认" }).click();
  await setup.getByText("demo-a medium · 日常").waitFor();
  assert.equal(calls.find(item => item.body?.action === "prepare").body.profile_id, "first");
  assert.equal(calls.filter(item => item.body?.action === "start").length, 0);
});

test("preflight retains history, discovers 24 suites, and refreshes unavailable model configuration", async t => {
  let model = false;
  const entries = [...benchmarks, ...Array.from({ length: 22 }, (_, i) => ({
    ...benchmarks[0], suite: "historic-suite-" + i, label: "公开基准 " + i,
  }))];
  const { page, calls } = await preview(t, { desktop: true, handle: ({ path, body }) => {
    if (path !== resource) return;
    if (!body) return { json: board({ benchmarks: entries, model_source: model ? "account" : null, results: [row()] }) };
    if (body.action === "inspect") return { json: inspect(body.suite, body.dataset_ref) };
  } });
  await page.goto(origin + base + "/formal");
  await page.getByText("0%", { exact: true }).waitFor();
  let setup = await openSetup(page);
  const select = setup.getByRole("combobox", { name: "基准" });
  assert.equal(await select.getByRole("option").count(), 25);
  await select.selectOption("historic-suite-21");
  await pickData(page, setup);
  await setup.getByText("请在「设置 → 模型」配置 gpt-6.2-sol。", { exact: true }).waitFor();
  assert.equal(await setup.getByRole("button", { name: "查看运行确认" }).isDisabled(), true);
  await setup.getByRole("button", { name: "关闭弹窗" }).click();
  model = true;
  await page.getByRole("button", { name: "刷新" }).click();
  setup = await openSetup(page);
  await setup.getByRole("combobox").selectOption("historic-suite-21");
  await pickData(page, setup);
  await setup.getByRole("button", { name: "查看运行确认" }).locator("xpath=self::*[not(@disabled)]").waitFor();
  assert.equal(calls.filter(item => item.body?.action === "start").length, 0);
});

test("a stale plan can be replaced with a newly authorized plan, using a different idempotency key", async t => {
  let attempt = 0;
  const { page, calls } = await preview(t, { desktop: true, handle: ({ path, body }) => {
    if (path !== resource) return;
    if (!body) return { json: board() };
    if (body.action === "inspect") return { json: inspect(body.suite, body.dataset_ref) };
    if (body.action === "prepare") return { json: plan(body, "plan-" + (++attempt)) };
    if (body.action === "start") return attempt === 1 ? { status: 409, json: {} } : { status: 403, json: {} };
  } });
  await page.goto(origin + base);
  const setup = await openSetup(page);
  await setup.getByRole("combobox").selectOption("tables");
  await pickData(page, setup);
  for (let i = 0; i < 2; i++) {
    await setup.getByRole("button", { name: "查看运行确认" }).click();
    const start = setup.getByRole("button", { name: "开始评测" });
    assert.equal(await start.isDisabled(), true);
    await setup.getByRole("checkbox").check();
    await start.click();
    if (i === 0) {
      await setup.getByRole("alert").getByText("目录或计划已失效，请重新选择或检查数据。").waitFor();
      await setup.getByRole("button", { name: "返回", exact: true }).click();
    }
  }
  await setup.getByRole("alert").getByText("当前连接没有本机评测权限。请重新打开桌面应用并检查账号。", { exact: true }).waitFor();
  assert.deepEqual(calls.filter(item => item.body?.action === "start").map(item => item.key), ["plan-1", "plan-2"]);
});

test("an account change discards old scores and pending reads", async t => {
  let finish;
  let oldReads = 0;
  const late = new Promise(resolve => { finish = resolve; });
  t.after(() => finish());
  const { page, calls } = await preview(t, { handle: async ({ path, auth }) => {
    const second = auth === "Bearer fixture-other-only";
    if (path === "/me/session" && second) return { json: { account_id: "eval-other", login_method: "bearer" } };
    if (path === "/me" && second) return { json: { nickname: "第二验收身份", use_memory: true } };
    if (path !== resource) return;
    if (second) return { json: { mode: "viewer", results: [row({ label: "第二账号成绩" })] } };
    if (++oldReads > 1) await late;
    return { json: { mode: "viewer", results: [row({ label: oldReads === 1 ? "原账号成绩" : "晚到旧账号成绩" })] } };
  } });
  await page.goto(origin + base);
  await page.getByRole("button", { name: /原账号成绩/ }).waitFor();
  await Promise.all([
    page.waitForRequest(request => request.url().endsWith(resource)),
    page.getByRole("button", { name: "刷新" }).click(),
  ]);
  await page.evaluate(() => sessionStorage.setItem("daraos-harness-session", "fixture-other-only"));
  await page.goto(origin + base);
  await page.getByRole("button", { name: /第二账号成绩/ }).waitFor();
  finish();
  assert.equal(await page.getByText(/旧账号成绩|原账号成绩/).count(), 0);
  assert.equal(calls.filter(item => item.path === resource && item.auth === "Bearer fixture-other-only").length, 1);
});

test("new evaluation shows one local prerequisite or dataset hint without exposing API reasons", async t => {
  const blocked = ["appworld", "gaia2-cli", "miulife", "tau2", "pare", "halo"];
  const rawReason = "Synthetic private dependency at C:\\isolated\\runtime";
  const entries = [...blocked, "gaia", "sheet"].map(suite => ({
    ...benchmarks[0], suite, label: suite, reason: blocked.includes(suite) ? rawReason : undefined,
  }));
  for (const english of [false, true]) {
    const { page, calls } = await preview(t, { desktop: true, english, dark: english, width: english ? 320 : 390,
      handle: ({ path, body }) => {
        if (path !== resource) return;
        if (!body) return { json: board({ benchmarks: entries, model_source: null }) };
        if (body.action === "inspect") return { json: {
          ...inspect(body.suite, body.dataset_ref),
          available: blocked.includes(body.suite) ? 2 : 0,
          reason: body.suite === "gaia" ? undefined : rawReason,
        } };
      },
    });
    const setupName = english ? "New evaluation" : "新建评测";
    await page.goto(origin + base);
    await page.getByRole("button", { name: setupName, exact: true }).click();
    const setup = page.getByRole("dialog", { name: setupName });
    const choice = setup.getByRole("combobox", { name: english ? "Benchmark" : "基准" });
    const hints = english
      ? [/local AppWorld.*scoring manifest/, /isolated Gaia2.*clock/, /Node\.js/, /tau2 simulator/, /PARE simulator/, /HALO simulator/]
      : [/本机 AppWorld.*评分清单/, /Gaia2 隔离环境.*时钟/, /Node\.js/, /tau2 模拟器/, /PARE 模拟器/, /HALO 模拟器/];
    for (const [i, suite] of blocked.entries()) {
      await choice.selectOption(suite);
      if (i === 0) await screenshot(page, english ? "simulator-setup-en-dark-320" : "simulator-setup-zh-light-390");
      const hint = setup.getByText(hints[i]);
      await hint.waitFor();
      assert.equal(await hint.count(), 1);
      assert.equal(await setup.getByText(/gpt-6\.2-sol|Synthetic private dependency/).count(), 0);
      assert.equal(await setup.getByRole("button", { name: english ? "Review run" : "查看运行确认" }).isDisabled(), true);
    }
    for (const suite of ["halo", "gaia", "sheet"]) {
      await choice.selectOption(suite);
      await page.evaluate(() => window.picks.push({ kind: "dataset", value: { ref: "data-ticket", label: "合成题库目录" } }));
      await setup.getByRole("button", { name: english ? "Select data" : "选择数据" }).click();
      await setup.getByText(/合成题库目录/).waitFor();
      const hintText = suite === "halo" ? hints[5] : suite === "gaia"
        ? (english ? "Select an authorized GAIA validation set." : "需要已授权的 GAIA 验证集。")
        : (english ? "No evaluation cases found. Check the selected folder." : "未找到评测题目，请检查所选目录。");
      const hint = setup.getByText(hintText);
      await hint.waitFor();
      assert.equal(await hint.count(), 1);
      assert.equal(await setup.getByText(/gpt-6\.2-sol|Synthetic private dependency/).count(), 0);
      assert.equal(await setup.getByRole("button", { name: english ? "Review run" : "查看运行确认" }).isDisabled(), true);
      if (suite === "gaia") await screenshot(page, english ? "gaia-en-dark-320" : "gaia-zh-light-390");
    }
    assert.ok(await setup.evaluate(el => el.scrollWidth <= el.clientWidth));
    assert.equal(calls.filter(item => item.method === "POST" && item.body?.action !== "inspect").length, 0);
  }
});
