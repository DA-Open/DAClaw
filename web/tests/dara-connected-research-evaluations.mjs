import assert from "node:assert/strict";
import { test } from "node:test";
import { base, board, inspect, openSetup, origin, pickData, plan, preview, queuePick, resource, row, screenshot, time } from "./researchWorkbenchFixture.mjs";

async function assertDisabledContrast(button) {
  assert.equal(await button.isDisabled(), true);
  const contrast = await button.evaluate(el => {
    const style = getComputedStyle(el);
    function luminance(rgb) {
      const [red, green, blue] = rgb.match(/\d+/g).slice(0, 3).map(channel => {
        const value = Number(channel) / 255;
        return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * red + 0.7152 * green + 0.0722 * blue;
    }
    const values = [luminance(style.color), luminance(style.backgroundColor)];
    return { opacity: style.opacity, ratio: (Math.max(...values) + 0.05) / (Math.min(...values) + 0.05) };
  });
  assert.equal(contrast.opacity, "1");
  assert.ok(contrast.ratio >= 4.5, `disabled contrast ${contrast.ratio}`);
}

test("long score lists scroll inside the research pane without moving the document", async t => {
  const results = Array.from({ length: 35 }, (_, i) => row({ id: "score-" + i }));
  const { page } = await preview(t, { handle: ({ path }) =>
    path === resource ? { json: { mode: "viewer", results } } : undefined });
  await page.goto(origin + base);
  const last = page.locator(".dara-workbench-scores tbody tr").last();
  await last.waitFor();
  for (const width of [720, 1280, 390]) {
    await page.setViewportSize({ width, height: 889 });
    await last.scrollIntoViewIfNeeded();
    const layout = await last.evaluate(el => {
      const pane = el.closest(".dara-research-content");
      const rect = el.getBoundingClientRect();
      return {
        pageOverflow: document.documentElement.scrollHeight - innerHeight,
        scrolled: pane.scrollTop > 0,
        visible: rect.top >= pane.getBoundingClientRect().top && rect.bottom <= innerHeight + 1,
      };
    });
    assert.ok(layout.pageOverflow <= 1 && layout.scrolled && layout.visible, JSON.stringify({ width, ...layout }));
  }
});

test("web and legacy URLs show authorized scores, a true zero, and no execution actions", async t => {
  const { page, calls } = await preview(t, { handle: ({ path }) => path === resource ? { json: {
    mode: "viewer", results: [row(), row({ id: "review", label: "待评分记录", kind: "human",
      graded: 0, total: null, reason: "C:\\private\\test.log", model: "private-model" })],
  } } : undefined });
  for (const path of [base, base + "/formal"]) {
    await page.goto(origin + path);
    await page.getByRole("heading", { name: "评测成绩", exact: true }).waitFor();
    const results = page.getByRole("table", { name: "评测成绩" });
    const scored = results.getByRole("row").filter({ hasText: "表格研究基准" });
    const pending = results.getByRole("row").filter({ hasText: "待评分记录" });
    await scored.getByText("0%", { exact: true }).waitFor();
    await scored.getByRole("cell").filter({ hasText: "0%" }).getByText("0 / 2", { exact: true }).waitFor();
    await pending.getByText("待人评", { exact: true }).waitFor();
    assert.equal(await pending.getByText("0%", { exact: true }).count(), 0);
    assert.equal(await page.getByRole("button", { name: "新建评测" }).count(), 0);
    await scored.getByRole("button").press("Enter");
    const detail = page.getByRole("dialog");
    await detail.getByText("0 / 2", { exact: true }).waitFor();
    assert.equal(await detail.getByText("private-model").count(), 0);
    await page.keyboard.press("Escape");
    await detail.waitFor({ state: "hidden" });
    assert.ok(await scored.getByRole("button").evaluate(el => el === document.activeElement));
    await screenshot(page, "scores-light-wide");
  }
  assert.equal(calls.filter(entry => entry.method === "POST").length, 0);
  assert.equal(calls.filter(entry => entry.path.startsWith(base) && entry.path !== resource).length, 0);
});

test("desktop confirms the exact budget, retries the same lost submission, reopens and stops the existing run", async t => {
  let active = null;
  let results = [];
  let attempts = 0;
  const { page, calls } = await preview(t, { desktop: true, dark: true, width: 390, height: 540,
    handle: ({ path, body, key }, route) => {
      if (path !== resource) return;
      if (!body) return { json: board({ active, results }) };
      if (body.action === "inspect") return { json: inspect(body.suite, body.dataset_ref) };
      if (body.action === "prepare") {
        assert.deepEqual(body, { action: "prepare", suite: "tables", dataset_ref: "data-ticket",
          output_ref: "output-ticket", offset: 0, count: 2 });
        return { json: { ...plan(body), model_source: "environment", output_label: "指定结果目录" } };
      }
      if (body.action === "start") {
        assert.deepEqual(body, { action: "start", plan_id: "plan-1", confirm_paid: true });
        assert.equal(key, "plan-1");
        active = row({ status: "running", finished: 1, graded: 0, submitted: 1, source: "local" });
        if (++attempts === 1) return route.abort("failed").then(() => false);
        return { status: 202, json: active };
      }
      if (body.action === "cancel") {
        assert.equal(body.id, active.id);
        return { json: { ...active, status: "cancelled" } };
      }
      if (body.action === "reveal") return { json: { opened: true } };
    },
  });
  await page.goto(origin + base);
  const setup = await openSetup(page);
  await setup.getByRole("combobox", { name: "基准" }).selectOption("tables");
  await queuePick(page, "dataset", null);
  await setup.getByRole("button", { name: "选择数据" }).click();
  await setup.getByText("尚未选择", { exact: true }).waitFor();
  await pickData(page, setup);
  await setup.getByText(/合成题库目录/).waitFor();
  await setup.getByText("可选 / 题库 2 / 11", { exact: true }).waitFor();
  assert.equal(await setup.getByRole("spinbutton", { name: "从第几题开始" }).inputValue(), "1");
  assert.equal(await setup.getByRole("spinbutton", { name: "运行题数" }).inputValue(), "1");
  await setup.getByRole("button", { name: "全部可用" }).click();
  await setup.getByText("默认目录", { exact: true }).waitFor();
  await queuePick(page, "output", { ref: "output-ticket", label: "指定结果目录" });
  await setup.getByRole("button", { name: "更改目录" }).click();
  await setup.getByText("指定结果目录", { exact: true }).waitFor();
  assert.ok(await setup.getByRole("button", { name: "查看运行确认" }).evaluate(el =>
    el.getBoundingClientRect().bottom <= el.closest("dialog").getBoundingClientRect().bottom));
  await screenshot(page, "dataset-dark-short-390");
  await setup.getByRole("button", { name: "查看运行确认" }).click();
  const consent = setup.getByRole("checkbox");
  await consent.waitFor();
  await assertDisabledContrast(setup.getByRole("button", { name: "开始评测" }));
  assert.equal(attempts, 0);
  await setup.getByText("gpt-6.2-sol low · 部署模型", { exact: true }).waitFor();
  await setup.getByText("6", { exact: true }).waitFor();
  assert.ok(await setup.evaluate(el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().height <= innerHeight));
  await screenshot(page, "confirm-dark-short-390");
  await consent.check();
  await setup.getByRole("button", { name: "开始评测", exact: true }).click();
  await setup.getByText("未收到启动回执，可重试原计划。").waitFor();
  await setup.getByRole("button", { name: "重试启动" }).click();
  const run = page.getByRole("dialog", { name: "评测运行" });
  await run.getByText("运行中", { exact: true }).waitFor();
  await screenshot(page, "running-dark-narrow");
  assert.equal(attempts, 2);
  await page.reload();
  await page.getByRole("heading", { name: "今天想聊些什么？" }).waitFor();
  await page.goto(origin + base + "/formal");
  await page.getByRole("button", { name: "查看运行" }).click();
  await run.getByText("1 / 2", { exact: true }).waitFor();
  assert.equal(attempts, 2);
  await run.getByRole("button", { name: "取消运行" }).click();
  await run.getByText("正在停止", { exact: true }).waitFor();
  assert.equal(await run.getByText("已取消", { exact: true }).count(), 0);
  assert.equal(await run.getByRole("button", { name: "取消运行" }).count(), 0);
  await screenshot(page, "stopping-dark-narrow");
  results = [{ ...active, status: "cancelled", can_reveal: true }];
  active = null;
  const detail = page.getByRole("dialog", { name: "评测结果" });
  await detail.getByText("已取消", { exact: true }).waitFor();
  await detail.getByRole("button", { name: "打开结果文件夹" }).click();
  assert.deepEqual(calls.filter(item => item.body?.action === "start").map(item => item.key), ["plan-1", "plan-1"]);
  assert.deepEqual(calls.filter(item => item.body?.action === "reveal").map(item => item.body.id), ["record"]);
});

test("old reads cannot overwrite changed inputs and download requires an explicit source and destination", async t => {
  let release;
  const late = new Promise(resolve => { release = resolve; });
  const { page, calls } = await preview(t, { desktop: true, width: 320, height: 475,
    handle: async ({ path, body }) => {
      if (path !== resource) return;
      if (!body) return { json: board() };
      if (body.action === "inspect") {
        await late;
        return { json: { ...inspect(body.suite, body.dataset_ref), label: "已失效的旧目录" } };
      }
      if (body.action === "download") {
        assert.deepEqual(body, { action: "download", suite: "memory", destination_ref: "download-ticket", confirm_download: true });
        return { json: inspect(body.suite, "downloaded-ref") };
      }
      if (body.action === "prepare") {
        assert.deepEqual(body, { action: "prepare", suite: "memory", dataset_ref: "downloaded-ref", offset: 1, count: 1 });
        return { json: plan(body) };
      }
    },
  });
  t.after(() => release());
  await page.goto(origin + base);
  const setup = await openSetup(page);
  await setup.getByRole("combobox").selectOption("tables");
  await pickData(page, setup);
  await setup.getByRole("button", { name: "正在检查…" }).waitFor();
  await setup.getByRole("combobox").selectOption("memory");
  await setup.getByRole("button", { name: "获取数据" }).click();
  const download = page.getByRole("dialog", { name: "获取评测数据" });
  await download.getByText("benchmarks.example.invalid", { exact: true }).waitFor();
  await download.getByText("1 MiB", { exact: true }).waitFor();
  assert.equal(await download.getByRole("button", { name: "确认获取" }).isDisabled(), true);
  await queuePick(page, "download", { ref: "download-ticket", label: "下载目标" });
  await download.getByRole("button", { name: "选择保存目录" }).click();
  await download.getByText("下载目标", { exact: true }).waitFor();
  assert.equal(await download.getByRole("button", { name: "确认获取" }).isDisabled(), true);
  await download.getByRole("checkbox").check();
  await download.getByRole("button", { name: "确认获取" }).click();
  await setup.getByText(/合成题库目录/).waitFor();
  release();
  await setup.getByRole("spinbutton", { name: "从第几题开始" }).fill("2");
  await setup.getByRole("button", { name: "查看运行确认" }).click();
  await setup.getByText("默认结果目录", { exact: true }).waitFor();
  await assertDisabledContrast(setup.getByRole("button", { name: "开始评测" }));
  assert.equal(await setup.getByText("已失效的旧目录").count(), 0);
  assert.equal(calls.filter(item => item.body?.action === "start").length, 0);
  await screenshot(page, "confirm-light-short-320");
});

test("editing the range while a plan is preparing prevents a late plan from being confirmed", async t => {
  let complete;
  const blocked = new Promise(resolve => { complete = resolve; });
  let prepares = 0;
  t.after(() => complete());
  const { page, calls } = await preview(t, { desktop: true, handle: async ({ path, body }) => {
    if (path !== resource) return;
    if (!body) return { json: board() };
    if (body.action === "inspect") return { json: inspect(body.suite, body.dataset_ref) };
    if (body.action === "prepare") {
      const ordinal = ++prepares;
      if (ordinal === 1) await blocked;
      return { json: { ...plan(body, "plan-" + ordinal), output_label: ordinal === 1 ? "过时计划" : "最新计划" } };
    }
  } });
  await page.goto(origin + base);
  const setup = await openSetup(page);
  await setup.getByRole("combobox").selectOption("tables");
  await pickData(page, setup);
  await setup.getByRole("button", { name: "查看运行确认" }).click();
  await setup.getByRole("button", { name: "正在检查…" }).waitFor();
  await setup.getByRole("spinbutton", { name: "运行题数" }).fill("2");
  await setup.getByRole("button", { name: "查看运行确认" }).click();
  await setup.getByText("最新计划", { exact: true }).waitFor();
  complete();
  assert.equal(await setup.getByText("过时计划", { exact: true }).count(), 0);
  assert.equal(await setup.getByRole("button", { name: "开始评测" }).isDisabled(), true);
  assert.deepEqual(calls.filter(item => item.body?.action === "prepare").map(item => item.body.count), [1, 2]);
  assert.equal(calls.filter(item => item.body?.action === "start").length, 0);
});

test("a lost start receipt can reopen after reload with the same plan, fresh consent and no saved directory ticket", async t => {
  let attempts = 0;
  let active;
  const models = ["a", "b"].map(id => ({ id, source: "account", model: "same-model", name: "服务 " + id }));
  const { page, calls } = await preview(t, { desktop: true, handle: ({ path, body }, route) => {
    if (path !== resource) return;
    if (!body) return { json: board({ active, models, default_profile: "a" }) };
    if (body.action === "inspect") return { json: inspect(body.suite, body.dataset_ref) };
    if (body.action === "prepare") {
      assert.equal(body.profile_id, "b");
      assert.equal(body.offset, 1);
      return { json: { ...plan(body), model: "same-model", profile_id: "b", recipient: "b.example" } };
    }
    if (body.action === "start") {
      if (++attempts === 1) return route.abort("failed").then(() => false);
      active = row({ status: "running", source: "local" });
      return { status: 202, json: active };
    }
  } });
  await page.goto(origin + base);
  const setup = await openSetup(page);
  await setup.getByRole("combobox", { name: "基准" }).selectOption("tables");
  await setup.getByRole("combobox", { name: "评测模型" }).selectOption("b");
  await pickData(page, setup, "only-in-page-memory");
  await setup.getByLabel("从第几题开始").fill("2");
  await setup.getByRole("button", { name: "查看运行确认" }).click();
  async function checkRecipient() {
    await setup.getByRole("checkbox", { name: /b\.example/ }).waitFor();
    await setup.getByText("same-model low · 服务 b").waitFor();
    assert.equal(await setup.getByText("从第几题开始").locator("..").locator("dd").innerText(), "2");
    assert.doesNotMatch(await setup.innerText(), /OpenAI|api\.openai\.com|服务 a/i);
  }
  await checkRecipient();
  await setup.getByRole("checkbox").check();
  await setup.getByRole("button", { name: "开始评测" }).click();
  await setup.getByText("未收到启动回执，可重试原计划。").waitFor();
  assert.ok(await page.evaluate(() => !Object.values(sessionStorage).some(value =>
    value.includes("only-in-page-memory") || value.includes("confirm_paid"))));
  await page.reload();
  await page.getByRole("heading", { name: "今天想聊些什么？" }).waitFor();
  await page.goto(origin + base);
  await openSetup(page);
  await setup.getByText("未收到启动回执，可重试原计划。").waitFor();
  await checkRecipient();
  await setup.getByText("任务评分", { exact: true }).waitFor();
  assert.equal(await setup.getByText(/已知.*题待评/).count(), 0);
  assert.equal(await setup.getByRole("button", { name: "重试启动" }).isDisabled(), true);
  assert.equal(attempts, 1);
  await setup.getByRole("checkbox").check();
  await setup.getByRole("button", { name: "重试启动" }).click();
  await page.getByRole("dialog", { name: "评测运行" }).waitFor();
  assert.deepEqual(calls.filter(item => item.body?.action === "start").map(item => item.key), ["plan-1", "plan-1"]);
  assert.equal(calls.filter(item => item.body?.action === "prepare").length, 1);
});

test("SQL compilation failures stay separate from task scores and pending submissions", async t => {
  const { page } = await preview(t, { handle: ({ path }) => path === resource ? { json: {
    mode: "viewer", results: [row({ suite: "spider2", label: "Spider 2.0", sql_compile_failed: 1,
      submitted: 1, graded: 0, planned: 1, finished: 1 })],
  } } : undefined });
  await page.goto(origin + base);
  await page.getByText("1 题 SQL 编译未通过，未执行整题评分").waitFor();
  assert.equal(await page.getByText("待评", { exact: true }).count(), 0);
});

test("mixed batches show the known pending count before payment and after restoring a lost start", async t => {
  let attempts = 0;
  let results = [];
  const { page, calls } = await preview(t, { desktop: true, dark: true, width: 320, height: 510,
    handle: ({ path, body, key }, route) => {
      if (path !== resource) return;
      if (!body) return { json: board({ results }) };
      if (body.action === "inspect") return { json: { ...inspect(body.suite, body.dataset_ref), available: 245, total: 245 } };
      if (body.action === "prepare") return { json: { ...plan(body, "plan-" + body.count), total: 245,
        ...(body.count === 245 ? { known_pending: 173 } : {}) } };
      if (body.action === "start") {
        assert.deepEqual(body, { action: "start", plan_id: "plan-245", confirm_paid: true });
        assert.equal(key, "plan-245");
        if (++attempts === 1) return route.abort("failed").then(() => false);
        const receipt = row({ id: "mixed-finished", planned: 245, total: 245, status: "interrupted",
          finished: 200, submitted: 190, graded: 60, passed: 44, source: "local" });
        results = [receipt];
        return { status: 202, json: receipt };
      }
    },
  });
  await page.goto(origin + base);
  const setup = await openSetup(page);
  await setup.getByRole("combobox").selectOption("tables");
  await pickData(page, setup, "m19-dataset-ticket");
  await setup.getByRole("button", { name: "全部可用" }).click();
  const review = setup.getByRole("button", { name: "查看运行确认" });
  const start = setup.getByRole("button", { name: "开始评测", exact: true });
  const consent = setup.getByRole("checkbox", { name: "允许将所选评测材料发送给 api.openai.com，调用可能计费。" });
  const mixed = setup.getByText("任务评分 · 已知 173 题待评", { exact: true });
  await review.click();
  await consent.waitFor();
  await screenshot(page, "mixed-prepare-dark-320");
  await mixed.waitFor({ timeout: 1200 });
  await setup.getByText("245 / 245", { exact: true }).waitFor();
  await setup.getByText("735", { exact: true }).waitFor();
  assert.equal(await start.isDisabled(), true);
  assert.ok(await setup.evaluate(el => el.scrollWidth <= el.clientWidth));
  assert.equal(await page.evaluate(() => sessionStorage.getItem("dara-workbench-pending:eval-owner")), null);

  await consent.check();
  await setup.getByRole("button", { name: "返回", exact: true }).click();
  await setup.getByRole("spinbutton", { name: "运行题数" }).fill("1");
  await review.click();
  await setup.getByText("任务评分", { exact: true }).waitFor();
  assert.equal(await mixed.count(), 0);
  assert.equal(await consent.isChecked(), false);
  assert.equal(await start.isDisabled(), true);
  assert.equal(attempts, 0);
  await setup.getByRole("button", { name: "返回", exact: true }).click();
  await setup.getByRole("button", { name: "全部可用" }).click();
  await review.click();
  await mixed.waitFor();
  await consent.check();
  await start.click();
  await setup.getByText("未收到启动回执，可重试原计划。").waitFor();
  const stored = await page.evaluate(() => JSON.parse(sessionStorage.getItem("dara-workbench-pending:eval-owner")));
  assert.equal(stored.known_pending, 173);
  assert.deepEqual(Object.keys(stored).sort(), ["plan_id", "suite", "split", "kind", "planned", "total",
    "max_calls", "model", "effort", "output_label", "model_source", "known_pending", "offset", "recipient"].sort());
  assert.ok(!JSON.stringify(stored).includes("m19-dataset-ticket"));

  await page.reload();
  await page.getByRole("heading", { name: "今天想聊些什么？" }).waitFor();
  await page.goto(origin + base);
  await openSetup(page);
  await mixed.waitFor();
  const retry = setup.getByRole("button", { name: "重试启动" });
  assert.equal(await consent.isChecked(), false);
  assert.equal(await retry.isDisabled(), true);
  await screenshot(page, "mixed-restored-dark-320");
  await consent.check();
  await retry.click();
  const detail = page.getByRole("dialog", { name: "评测结果" });
  const processed = detail.locator("dl > div").filter({ has: page.getByText("已处理", { exact: true }) });
  await processed.getByText("200 / 245", { exact: true }).waitFor();
  await detail.locator(".dara-workbench-score-value").getByText("44 / 60", { exact: true }).waitFor();
  await detail.getByText("待评 130", { exact: true }).waitFor();
  assert.equal(await detail.getByText(/173/).count(), 0);
  assert.equal(await page.evaluate(() => JSON.parse(sessionStorage.getItem("dara-workbench-pending:eval-owner"))), null);
  assert.deepEqual(calls.filter(item => item.body?.action === "start").map(item => item.key), ["plan-245", "plan-245"]);
  await screenshot(page, "mixed-result-dark-320");
});

test("English plan results label only a valid mixed task or component count", async t => {
  const cases = [
    { kind: "component", known_pending: 1, text: "Component check · 1 case needs separate scoring" },
    { kind: "task", known_pending: 2, text: "Task score · 2 cases need separate scoring" },
    ...[undefined, null, 0, 3, 4, -1, 1.5, "1"].map(known_pending => ({ kind: "task", known_pending, text: "Task score" })),
    { kind: "pending", known_pending: 1, text: "Awaiting score" },
  ];
  let index = 0;
  const { page, calls } = await preview(t, { desktop: true, english: true, dark: true, width: 390, height: 510,
    handle: ({ path, body }) => {
      if (path !== resource) return;
      if (!body) return { json: board() };
      if (body.action === "inspect") return { json: { ...inspect(body.suite, body.dataset_ref), available: 3 } };
      if (body.action === "prepare") {
        const { kind, known_pending } = cases[index++];
        return { json: { ...plan(body), kind, known_pending } };
      }
    },
  });
  await page.goto(origin + base);
  await page.getByRole("button", { name: "New evaluation", exact: true }).click();
  const setup = page.getByRole("dialog", { name: "New evaluation" });
  await setup.getByRole("combobox").selectOption("tables");
  await queuePick(page, "dataset", { ref: "fixture", label: "Fixture dataset" });
  await setup.getByRole("button", { name: "Select data", exact: true }).click();
  await setup.getByRole("button", { name: "All available" }).click();
  for (const [caseIndex, { text }] of cases.entries()) {
    await setup.getByRole("button", { name: "Review run" }).click();
    await setup.getByText(text, { exact: true }).waitFor();
    assert.ok(await setup.evaluate(el => el.scrollWidth <= el.clientWidth));
    if (caseIndex === 0) await screenshot(page, "mixed-component-en-dark-390");
    await setup.getByRole("button", { name: "Back", exact: true }).click();
  }
  assert.equal(calls.filter(item => item.body?.action === "start").length, 0);
});

test("localhost is read only without the bridge or desktop mode, and unavailable catalogs never trigger the old API", async t => {
  for (const fixture of [{ mode: "desktop", bridge: false }, { mode: "viewer", bridge: true }, { mode: "missing", bridge: true }]) {
    const { page, calls } = await preview(t, { desktop: fixture.bridge, english: true, dark: true, width: 320,
      handle: ({ path }) => path === resource ? fixture.mode === "missing" ? { status: 404, json: {} }
        : { json: board({ mode: fixture.mode, active: row({ status: "running" }),
          results: [row({ kind: "component", passed: 1 }), row({ id: "offline", label: "Historic check", kind: "offline", graded: 0 })] }) } : undefined });
    await page.goto(origin + base);
    await page.getByRole("heading", { name: "Evaluation results" }).waitFor();
    if (fixture.mode !== "missing") {
      await page.getByText("Component check", { exact: true }).waitFor();
      await page.getByText("50%", { exact: true }).waitFor();
      await page.getByText("Offline validation", { exact: true }).waitFor();
      await screenshot(page, "scores-dark-narrow-320");
    } else await page.getByText(/does not provide unified results/).waitFor();
    assert.equal(await page.getByRole("button", { name: "New evaluation" }).count(), 0);
    assert.equal(await page.getByRole("button", { name: "View run" }).count(), 0);
    assert.ok(await page.locator(".dara-research-content").evaluate(el => el.scrollWidth <= el.clientWidth));
    assert.equal(calls.filter(item => item.path.startsWith(base) && (item.path !== resource || item.method !== "GET")).length, 0);
  }
});

test("the old leaderboard URL shows stored non-seed rows and stays read only", async t => {
  const accepted = { benchmark: "published", score: 0, model: "model", harness: "harness", metric: "pass rate",
    split: "test", date: time, source: "official" };
  const { page, calls } = await preview(t, { handle: ({ path }) => path === "/research/leaderboard" ? { json: { raw: {
    entries: [accepted, { ...accepted, benchmark: "example-seed", score: 99, source: "seed" }],
    benchmarks: [{ id: "published", name: "真实历史回执" }],
  } } } : path === resource ? { json: { mode: "viewer", results: [] } } : undefined });
  await page.goto(origin + "/research/leaderboard");
  await page.getByRole("heading", { name: "历史榜单" }).waitFor();
  await page.getByText("真实历史回执", { exact: true }).waitFor();
  await page.getByText("0%", { exact: true }).waitFor();
  assert.equal(await page.getByText("99%", { exact: true }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "新建评测" }).count(), 0);
  await page.getByRole("link", { name: "返回评测成绩" }).click();
  await page.getByText("暂无可查看的成绩。", { exact: true }).waitFor();
  assert.equal(calls.filter(item => item.method === "POST").length, 0);
});

test("mixed scores present valid denominators, long datasets and run outcomes at every width", async t => {
  const records = [
    row({ id: "sheet-zero", suite: "sheet", label: "SpreadsheetBench", split: "verified", graded: 1, total: 3671 }),
    row({ id: "action", suite: "appworld", label: "AppWorld", split: "test_challenge",
      planned: 3, finished: 3, submitted: 2, graded: 2, passed: 2, total: 100, source: "local" }),
    row({ id: "memory", suite: "longmemeval-v2", label: "LongMemEval-V2", split: "official_temporal_reference_benchmark_public_evaluation_split",
      kind: "human", graded: 0, total: null }),
    row({ id: "query", suite: "spider2", label: "Spider 2.0 Lite", kind: "component", graded: 1, passed: 1, total: 547 }),
    row({ id: "data", suite: "dsbench", label: "DSBench", status: "failed", kind: "pending",
      finished: 1, submitted: 0, graded: 0, total: 446, errors: 1 }),
    row({ id: "step", suite: "dabstep", label: "DABstep", split: "public-dev", graded: 2, passed: 1 }),
    row({ id: "gaia2", suite: "gaia2", label: "GAIA2", status: "interrupted", kind: "pending",
      finished: 0, submitted: 0, graded: 0, total: null, calls: null }),
    row({ id: "persona", suite: "personamem-v3", label: "PersonaMem-v3", kind: "human", graded: 0 }),
    row({ id: "chart", suite: "dv-world", label: "DV-World", kind: "component", graded: 2, passed: 1 }),
    row({ id: "sheet-repeat", suite: "sheet", label: "SpreadsheetBench", split: "verified_holdout", passed: 1,
      total: 3671, created_at: "2026-12-15T08:00:00Z" }),
  ];
  for (const dark of [false, true]) {
    const theme = dark ? "dark" : "light";
    let results = records;
    const { page, calls } = await preview(t, { dark, width: 1280, height: 1060, desktop: dark, handle: ({ path }) =>
      path === resource ? { json: dark ? board({ results }) : { mode: "viewer", results } } : undefined });
    await page.goto(origin + base);
    const table = page.getByRole("table", { name: "评测成绩" });
    await table.waitFor();
    assert.equal(await table.getByRole("row").count(), 11);
    const zero = table.getByRole("row").filter({ has: page.getByRole("button", { name: "SpreadsheetBench verified", exact: true }) });
    await zero.getByRole("cell").getByText("0 / 1", { exact: true }).waitFor();
    assert.equal(await zero.getByText("0%", { exact: true }).count(), 0);
    await zero.getByText(/2 \/ 3,671$/).waitFor();
    assert.equal(await zero.getByText(/已完成 2/).count(), 0);
    await table.getByRole("row").filter({ hasText: "DSBench" }).getByText("运行失败", { exact: true }).waitFor();
    await table.getByRole("row").filter({ hasText: "GAIA2" }).getByText("已中断", { exact: true }).waitFor();
    await table.getByRole("row").filter({ hasText: "GAIA2" }).getByText("未提交", { exact: true }).waitFor();
    assert.equal(await page.getByRole("button", { name: "新建评测" }).count(), Number(dark));
    await screenshot(page, `mixed-${theme}-wide`);

    for (const width of [717, 390, 320]) {
      await page.setViewportSize({ width, height: 875 });
      assert.ok(await page.locator(".dara-research-content").evaluate(el => el.scrollWidth <= el.clientWidth), `${theme}: ${width}px`);
      await table.getByText("official_temporal_reference_benchmark_public_evaluation_split", { exact: true }).waitFor();
      if (width === 390 || width === 320) await screenshot(page, `mixed-${theme}-${width}`);
    }
    const filter = page.getByRole("combobox", { name: "筛选基准" });
    await filter.selectOption("sheet");
    assert.equal(await table.getByRole("row").count(), 3);
    const trigger = zero.getByRole("button");
    await trigger.press("Enter");
    const detail = page.getByRole("dialog", { name: "评测结果" });
    await detail.getByText("0 / 1", { exact: true }).waitFor();
    await page.keyboard.press("Escape");
    await detail.waitFor({ state: "hidden" });
    assert.ok(await trigger.evaluate(el => el === document.activeElement && getComputedStyle(el).outlineStyle !== "none"));
    await filter.selectOption("");
    results = [];
    await page.getByRole("button", { name: "刷新" }).click();
    await page.getByText("暂无可查看的成绩。", { exact: true }).waitFor();
    await screenshot(page, `empty-${theme}-narrow`);
    assert.equal(calls.filter(item => item.method === "POST").length, 0);
  }
});
