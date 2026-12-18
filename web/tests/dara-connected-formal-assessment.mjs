import assert from "node:assert/strict";
import { test } from "node:test";
import { base, board, origin, preview, resource, row, screenshot } from "./researchWorkbenchFixture.mjs";

const records = [
  row({ id: "component", kind: "component", label: "组件检查回执", passed: 2,
    reason: "<strong>raw output</strong>", revision: "353693ea3512" }),
  row({ id: "invalid", label: "损坏分母", passed: 3, graded: 2 }),
  row({ id: "human", kind: "human", label: "人工复审", passed: 1, graded: 1 }),
  row({ id: "failure", status: "interrupted", kind: "pending", label: "执行中断", graded: 0, calls: null,
    revision: "cd891337dd37", reason: "C:\\private\\failed.log" }),
  row({ id: "legacy", label: "旧整题回执", passed: 1, graded: 2 }),
  row({ id: "offline", source: "offline", kind: "offline", label: "旧离线验证", graded: 0, calls: 0 }),
];

test("task scores, components, invalid denominators and old offline rows keep their distinct scopes", async t => {
  const { page } = await preview(t, { desktop: true, handle: ({ path }) => path === resource
    ? { json: board({ results: records }) } : undefined });
  await page.goto(origin + base + "/formal");
  const table = page.getByRole("table", { name: "评测成绩" });
  const component = table.getByRole("row").filter({ hasText: "组件检查回执" });
  await component.getByText("100%", { exact: true }).waitFor();
  await component.getByText("组件检查", { exact: true }).waitFor();
  const legacy = table.getByRole("row").filter({ hasText: "旧整题回执" });
  await legacy.getByText("50%", { exact: true }).waitFor();
  await legacy.getByText("任务评分", { exact: true }).waitFor();
  await table.getByRole("row").filter({ hasText: "损坏分母" }).getByText("未评分", { exact: true }).waitFor();
  await table.getByRole("row").filter({ hasText: "人工复审" }).getByText("人评", { exact: true }).waitFor();
  await table.getByRole("row").filter({ hasText: "旧离线验证" }).getByText("离线验证", { exact: true }).waitFor();
  await component.getByRole("button").click();
  const detail = page.getByRole("dialog", { name: "评测结果" });
  await detail.getByText("353693ea3512", { exact: true }).waitFor();
  await detail.getByText("2 / 2", { exact: true }).first().waitFor();
  assert.equal(await detail.getByText(/raw output/).count(), 0);
  await detail.getByRole("button", { name: "关闭弹窗" }).click();
  await legacy.getByRole("button").click();
  await detail.getByText("50%", { exact: true }).waitFor();
  assert.equal(await detail.getByText("353693ea3512", { exact: true }).count(), 0);
});

test("English narrow details keep unknown calls and an interruption separate from human review", async t => {
  const { page } = await preview(t, { desktop: true, english: true, dark: true, width: 390, height: 510,
    handle: ({ path }) => path === resource ? { json: board({ results: records }) } : undefined });
  await page.goto(origin + base);
  const detail = page.getByRole("dialog", { name: "Result details" });
  await page.getByRole("button", { name: /执行中断/ }).press("Enter");
  await detail.getByText("Interrupted", { exact: true }).waitFor();
  await detail.getByText("Unavailable", { exact: true }).waitFor();
  await detail.getByText("cd891337dd37", { exact: true }).waitFor();
  assert.equal(await detail.getByText(/private/).count(), 0);
  assert.equal(await detail.getByText("0%", { exact: true }).count(), 0);
  await screenshot(page, "detail-english-dark-narrow");
  await detail.getByRole("button", { name: "Close dialog" }).press("Enter");
  await page.getByRole("button", { name: /人工复审/ }).press("Enter");
  await detail.getByText(/Human review/).waitFor();
  assert.equal(await detail.getByText("100%", { exact: true }).count(), 0);
  assert.equal(await detail.getByText("cd891337dd37", { exact: true }).count(), 0);
});

test("one scored case uses counts in the results table and retains the percentage in details", async t => {
  const oneCase = { planned: 1, finished: 1, submitted: 1, graded: 1 };
  const results = [
    row({ ...oneCase, id: "one-pass", label: "单题通过", passed: 1, total: 135, source: "imported" }),
    row({ ...oneCase, id: "one-fail", label: "单题未通过", passed: 0, kind: "component" }),
    row({ id: "two-graded", label: "多题对照", passed: 1 }),
    row({ ...oneCase, id: "bad-single", label: "分母无效", passed: 2 }),
  ];
  const { page } = await preview(t, { dark: true, width: 320, height: 860,
    handle: ({ path }) => path === resource ? { json: { mode: "viewer", results } } : undefined });
  await page.goto(origin + base);
  const table = page.getByRole("table", { name: "评测成绩" });
  const listRow = name => table.getByRole("row").filter({ has: page.getByText(name, { exact: true }) });
  const pass = listRow("单题通过");
  const fail = listRow("单题未通过");
  await pass.waitFor();
  await screenshot(page, "one-scored-case-zh-dark-320");

  for (const width of [320, 1280]) {
    await page.setViewportSize({ width, height: 860 });
    for (const [item, count] of [[pass, "1 / 1"], [fail, "0 / 1"]]) {
      assert.equal(await item.getByText(/[%％]/).count(), 0);
      await item.getByRole("cell", { name: "通过数 / 已评分数 " + count, exact: true })
        .locator("strong").getByText(count, { exact: true }).waitFor();
    }
    await pass.getByText(/1 \/ 135$/).waitFor();
    await pass.getByText("任务评分", { exact: true }).waitFor();
    await pass.getByText("导入 · 未签名", { exact: true }).waitFor();
    await fail.getByText("组件检查", { exact: true }).waitFor();
    const multiple = listRow("多题对照");
    await multiple.getByText("50%", { exact: true }).waitFor();
    await multiple.getByText("1 / 2", { exact: true }).waitFor();
    await listRow("分母无效").getByText("未评分", { exact: true }).waitFor();
    assert.equal(await listRow("分母无效").getByText("2 / 1", { exact: true }).count(), 0);
    assert.ok(await table.evaluate(el => el.scrollWidth <= el.clientWidth));
  }
  await screenshot(page, "one-scored-case-zh-dark-wide");
  await pass.getByRole("button").press("Enter");
  const detail = page.getByRole("dialog", { name: "评测结果" });
  await detail.getByText("100%", { exact: true }).waitFor();
  await detail.locator(".dara-workbench-score-value").getByText("1 / 1", { exact: true }).waitFor();
  await page.keyboard.press("Escape");
  await detail.waitFor({ state: "hidden" });
  assert.ok(await pass.getByRole("button").evaluate(button => button === document.activeElement));
});

test("submission, scoring and execution are distinct in incomplete and imported rows", async t => {
  const results = [
    row({ id: "sheet-draft", suite: "sheet", label: "SpreadsheetBench", kind: "task", graded: 0, submitted: 2 }),
    row({ id: "no-submission", label: "未产生交付的批次", kind: "task", submitted: 0, graded: 0 }),
    row({ id: "mixed", label: "部分已评分", planned: 5, finished: 4, submitted: 3, graded: 1,
      passed: 0, status: "interrupted", total: 3671, source: "imported", calls: null }),
    row({ id: "human-mixed", label: "部分送交人工", kind: "human", planned: 4, finished: 4, submitted: 2, graded: 0 }),
    row({ id: "draft-mixed", label: "部分交付待评", kind: "task", planned: 4, finished: 4, submitted: 1, graded: 0 }),
  ];
  const { page } = await preview(t, { desktop: true, dark: true, width: 390, height: 880,
    handle: ({ path }) => path === resource ? { json: board({ results }) } : undefined });
  await page.goto(origin + base);
  const scores = page.getByRole("table", { name: "评测成绩" });
  await scores.getByRole("columnheader", { name: /得分.*通过数.*已评分数/ }).waitFor();
  const listRow = (name) => scores.getByRole("row").filter({ hasText: name });
  await listRow("SpreadsheetBench").getByText("待评", { exact: true }).waitFor();
  await listRow("未产生交付的批次").getByText("未提交", { exact: true }).waitFor();
  assert.equal(await listRow("未产生交付的批次").getByText("待评", { exact: true }).count(), 0);
  const mixed = listRow("部分已评分");
  await mixed.getByText("0 / 1", { exact: true }).waitFor();
  assert.equal(await mixed.getByText("0%", { exact: true }).count(), 0);
  await mixed.getByText("待评 2", { exact: true }).waitFor();
  await mixed.getByText("未提交 2", { exact: true }).waitFor();
  await mixed.getByText(/5 \/ 3,671$/).waitFor();
  await mixed.getByText("已中断", { exact: true }).waitFor();
  assert.equal(await mixed.getByText(/已完成/).count(), 0);
  await listRow("部分送交人工").getByText("待人评 2", { exact: true }).waitFor();
  await listRow("部分送交人工").getByText("未提交 2", { exact: true }).waitFor();
  await listRow("部分交付待评").getByText("待评 1", { exact: true }).waitFor();
  await listRow("部分交付待评").getByText("未提交 3", { exact: true }).waitFor();
  await screenshot(page, "mixed-submission-dark-390");
  await mixed.getByRole("button").press("Enter");
  const details = page.getByRole("dialog", { name: "评测结果" });
  await details.getByText("0%", { exact: true }).waitFor();
  await details.getByText("导入 · 未签名", { exact: true }).waitFor();
  await details.getByText("已处理", { exact: true }).waitFor();
  await details.getByText("4 / 5", { exact: true }).waitFor();
  await details.getByText("未记录", { exact: true }).waitFor();
  assert.equal(await details.getByText("已完成", { exact: true }).count(), 0);
  await screenshot(page, "imported-interrupted-dark-390");
});

test("MemoryAgentBench metrics reconcile to the total and appear only in the localized detail", async t => {
  const memory = row({ suite: "memoryagentbench", planned: 6, finished: 6, submitted: 5, graded: 5, passed: 3 });
  const metrics = { exact_match: { passed: 0, graded: 1 }, substring_exact_match: { passed: 3, graded: 4 } };
  const results = [
    { ...memory, id: "both", label: "MemoryAgentBench", metrics },
    { ...memory, id: "single", label: "MemoryAgentBench single", graded: 4, metrics: { substring_exact_match: metrics.substring_exact_match } },
    { ...memory, id: "old", label: "Old receipt" },
    { ...memory, id: "total", label: "Invalid graded total", metrics: { ...metrics, exact_match: { passed: 0, graded: 2 } } },
    { ...memory, id: "passed", label: "Invalid passed total", metrics: { ...metrics, exact_match: { passed: 1, graded: 1 } } },
    { ...memory, id: "negative", label: "Invalid negative count",
      metrics: { exact_match: { passed: -1, graded: 1 }, substring_exact_match: { passed: 4, graded: 4 } } },
    { ...memory, id: "empty", label: "Empty group",
      metrics: { exact_match: { passed: 0, graded: 0 }, substring_exact_match: { passed: 3, graded: 5 } } },
    { ...memory, id: "unknown", label: "Unknown metric", metrics: { ...metrics, unsupported: { passed: 1, graded: 1 } } },
    { ...memory, id: "wrong-suite", suite: "sheet", label: "Other benchmark", metrics },
  ];

  for (const english of [false, true]) {
    const label = english ? { detail: "Result details", title: "Evaluation results", exact: "Exact match",
      contains: "Substring match", overall: "Per-question pass rate" }
      : { detail: "评测结果", title: "评测成绩", exact: "完全匹配", contains: "包含匹配", overall: "按题通过率" };
    const { page, calls } = await preview(t, { desktop: english, english, dark: english, width: english ? 320 : 390, height: 820,
      handle: ({ path }) => path !== resource ? undefined
        : { json: english ? board({ results }) : { mode: "viewer", results } } });
    await page.goto(origin + base);
    const table = page.getByRole("table", { name: label.title });
    const first = table.getByRole("button", { name: "MemoryAgentBench test", exact: true });
    await first.waitFor();
    await table.getByRole("row").filter({ has: page.getByRole("button", { name: "MemoryAgentBench test", exact: true }) })
      .getByText("60%", { exact: true }).waitFor();
    assert.equal(await table.getByText(label.exact, { exact: true }).count(), 0);
    assert.equal(await table.getByText(label.contains, { exact: true }).count(), 0);
    assert.equal(await table.getByText(label.overall, { exact: true }).count(), 0);

    await first.press("Enter");
    const dialog = page.getByRole("dialog", { name: label.detail });
    const metricValue = (name) => dialog.locator("dl > div").filter({ has: page.getByText(name, { exact: true }) }).locator("dd");
    await metricValue(label.exact).getByText("0 / 1", { exact: true }).waitFor();
    await metricValue(label.contains).getByText("3 / 4", { exact: true }).waitFor();
    await dialog.getByText(label.overall, { exact: true }).waitFor();
    await dialog.getByText("60%", { exact: true }).waitFor();
    assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
    const metricLines = await dialog.locator(".dara-workbench-metric dt").evaluateAll(terms => terms.map(term => {
      const range = document.createRange();
      range.selectNodeContents(term);
      return range.getClientRects().length;
    }));
    assert.deepEqual(metricLines, [1, 1]);
    await screenshot(page, english ? "memoryagentbench-detail-en-dark-320" : "memoryagentbench-detail-zh-light-390");
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });

    await table.getByRole("button", { name: "MemoryAgentBench single test", exact: true }).press("Enter");
    await metricValue(label.contains).getByText("3 / 4", { exact: true }).waitFor();
    assert.equal(await metricValue(label.exact).count(), 0);
    assert.equal(await dialog.getByText(label.overall, { exact: true }).count(), 0);
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });

    for (const { label: receipt } of results.slice(2)) {
      await table.getByRole("button", { name: receipt + " test", exact: true }).press("Enter");
      await dialog.waitFor();
      assert.equal(await metricValue(label.contains).count(), 0, receipt);
      assert.equal(await metricValue(label.exact).count(), 0, receipt);
      assert.equal(await dialog.getByText(label.overall, { exact: true }).count(), 0, receipt);
      await page.keyboard.press("Escape");
      await dialog.waitFor({ state: "hidden" });
    }
    assert.equal(calls.filter(item => item.method === "POST").length, 0);
  }
});

test("unsigned imports are identified in viewer and desktop score lists without relabeling other results", async t => {
  const results = [
    row({ id: "imported", label: "AppWorld", source: "imported", total: null }),
    row({ id: "imported-pending", label: "PARE", source: "imported", kind: "pending", graded: 0, passed: 0 }),
    row({ id: "component", label: "HALO", source: "local", kind: "component", passed: 1 }),
    row({ id: "formal", label: "SpreadsheetBench", source: "formal", graded: 0, submitted: 0 }),
  ];
  for (const english of [false, true]) {
    const { page } = await preview(t, {
      desktop: english, english, dark: english, width: english ? 320 : 390, height: 870,
      handle: ({ path }) => path === resource ? { json: english ? board({ results }) : { mode: "viewer", results } } : undefined,
    });
    await page.goto(origin + base);
    const table = page.getByRole("table", { name: english ? "Evaluation results" : "评测成绩" });
    await table.getByText("AppWorld", { exact: true }).waitFor();
    await screenshot(page, english ? "score-sources-en-dark-320" : "score-sources-zh-light-390");
    const scoreRow = (label) => table.getByRole("row").filter({ hasText: label });
    const source = english ? "Imported · Unsigned" : "导入 · 未签名";
    await scoreRow("AppWorld").getByText(source, { exact: true }).waitFor();
    await scoreRow("PARE").getByText(source, { exact: true }).waitFor();
    assert.equal(await table.getByText(source, { exact: true }).count(), 2);
    await scoreRow("AppWorld").getByText("0%", { exact: true }).waitFor();
    await scoreRow("AppWorld").getByText(/2 \/ —$/).waitFor();
    await scoreRow("PARE").getByText(english ? "Pending score" : "待评", { exact: true }).waitFor();
    await scoreRow("HALO").getByText(english ? "Component check" : "组件检查", { exact: true }).waitFor();
    await scoreRow("SpreadsheetBench").getByText(english ? "Not submitted" : "未提交", { exact: true }).waitFor();
    assert.ok(await table.evaluate(el => el.scrollWidth <= el.clientWidth));
    if (english) {
      await page.setViewportSize({ width: 1280, height: 900 });
      await scoreRow("AppWorld").getByText(source, { exact: true }).waitFor();
      await screenshot(page, "score-sources-desktop-en-dark");
    }
  }
});
