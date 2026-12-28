export const workbenchPath = "/research/evaluations/workbench";

export type Scope = "task" | "component" | "pending" | "human" | "offline";
export type Status = "running" | "cancelling" | "completed" | "cancelled" | "failed" | "interrupted";
const memoryMetrics = ["exact_match", "substring_exact_match"] as const;
type MemoryMetric = (typeof memoryMetrics)[number];
type MetricCount = { graded: number; passed: number };
export type Row = {
  id: string; suite: string; label: string; split: string; kind: Scope; status: Status;
  created_at: string; updated_at: string; total: number | null; planned: number; finished: number; submitted: number;
  graded: number; passed: number; errors: number; calls: number | null; max_calls: number | null; model: string | null;
  effort?: string; metrics?: Partial<Record<MemoryMetric, MetricCount>>; sql_compile_failed?: number;
  revision?: string; reason?: string; can_reveal?: boolean; source: "local" | "formal" | "offline" | "imported";
};
export type Suite = {
  suite: string; label: string; group: "data" | "memory" | "action" | "proactive"; kind: Scope;
  calls_per_case: number; homepage?: string; download?: { bytes: number; host: string }; reason?: string;
};
export type Board = {
  mode: "viewer" | "desktop"; results: Row[]; active?: Row | null; benchmarks?: Suite[];
  model?: string; effort?: string; model_source?: "environment" | "account" | null;
  models?: { id: string; name: string; model: string; source: "environment" | "account" }[];
  default_profile?: string | null;
};
export type Inspection = {
  suite: string; dataset_ref: string; split: string; available: number; total: number; kind: Scope;
  calls_per_case: number; reason?: string; label: string;
};
export type Plan = {
  plan_id: string; suite: string; split: string; kind: Scope; planned: number; total: number; max_calls: number;
  model: string; effort: string; output_label: string; model_source: "environment" | "account";
  profile_id?: string; recipient: string; offset: number;
  known_pending?: number;
};

export const workbenchCopy = {
  zh: {
    heading: "评测成绩", setup: "新建评测", progress: "评测运行", detail: "评测结果", legacy: "历史榜单",
    toScores: "返回评测成绩", close: "关闭弹窗", refresh: "刷新", loading: "正在读取成绩…",
    unavailable: "当前服务暂不提供统一成绩，可查看历史榜单。", readError: "成绩暂时无法读取，请刷新重试。",
    readDenied: "当前账号无权查看成绩，请检查登录账号。",
    empty: "暂无可查看的成绩。", noMatch: "没有匹配的成绩。", benchmark: "基准", score: "得分",
    finished: "已完成", processed: "已处理", coverage: "本次 / 题库", availableScope: "可选 / 题库", unscored: "未评分",
    unsubmitted: "未提交", pendingScore: "待评", pendingHuman: "待人评", humanReview: "人评",
    scope: "数据范围", time: "时间", type: "结果类型", all: "全部", filter: "筛选基准",
    scored: "通过数 / 已评分数", delivered: "已交付", errors: "出错题数", calls: "模型调用", unknown: "未记录",
    perQuestionPassRate: "按题通过率", memoryMetrics: { exact_match: "完全匹配", substring_exact_match: "包含匹配" },
    version: "运行版本", origin: "来源", state: "运行状态", model: "模型", metric: "指标",
    status: { running: "运行中", cancelling: "正在停止", completed: "已完成", cancelled: "已取消", failed: "运行失败", interrupted: "已中断" },
    kind: { task: "任务评分", component: "组件检查", pending: "待评分", human: "待人评", offline: "离线验证" },
    source: { local: "本机运行", formal: "正式历史", offline: "离线历史", imported: "导入 · 未签名" },
    chooseSuite: "选择基准", dataset: "数据集", chooseDataset: "选择数据", noDataset: "尚未选择",
    download: "获取数据", homepage: "来源主页", chooseOutput: "更改目录", defaultOutput: "默认目录", useDefault: "恢复默认", output: "保存位置",
    startAt: "从第几题开始", count: "运行题数", allCases: "全部可用", review: "查看运行确认", inspect: "检查数据",
    checking: "正在检查…", blockedSuite: "此基准暂不可用，可试选其他基准。", inspectBlocked: "请检查依赖或重新选择数据。",
    noDatasetCases: "未找到评测题目，请检查所选目录。", gaiaDataset: "需要已授权的 GAIA 验证集。",
    simulatorRequirements: {
      appworld: "请配置本机 AppWorld 与评分清单。",
      "gaia2-cli": "请配置 Gaia2 隔离环境和场景时钟。",
      miulife: "请在本机安装 Node.js。",
      tau2: "请配置 tau2 模拟器环境。",
      pare: "请配置 PARE 模拟器环境。",
      halo: "请配置 HALO 模拟器环境。",
    },
    confirmDownload: "确认获取", downloadTitle: "获取评测数据", destination: "选择保存目录", publicSource: "下载来源",
    expectedSize: "大小", downloadPending: "正在获取…", authorizeDownload: "允许从该来源下载到所选目录",
    confirmStart: "开始评测", retryStart: "重试启动", startPending: "正在启动…", maxCalls: "调用上限",
    knownPending: (count: number) => `已知 ${countText(count)} 题待评`,
    paid: (host: string) => `允许将所选评测材料发送给 ${host}，调用可能计费。`,
    sqlFailed: (n: number) => `${countText(n)} 题 SQL 编译未通过，未执行整题评分`,
    accountModel: "账号模型", configuredModel: "部署模型", noModel: "请在「设置 → 模型」配置 gpt-6.2-sol。",
    evaluationModel: "评测模型", effort: "推理强度", levels: ["低", "中", "高"], chooseModel: "选择模型",
    missingProfile: "请在「设置 → 模型」保存可用的账号模型。", missingRange: "起始题号和题数须在可用范围内。",
    gaia2Partition: "任务分区", gaia2Folder: "请选择含 hf/data 的 gaia2-cli 目录，并检查所选分区文件。", needDataset: "请先选择评测数据。",
    back: "返回", cancel: "取消运行", open: "查看运行", reveal: "打开结果文件夹",
    retry: "重试", requestError: "操作未完成，请重试。", rejected: "当前连接没有本机评测权限。请重新打开桌面应用并检查账号。",
    invalid: "目录或计划已失效，请重新选择或检查数据。", startUnknown: "未收到启动回执，可重试原计划。",
  },
  en: {
    heading: "Evaluation results", setup: "New evaluation", progress: "Evaluation run", detail: "Result details", legacy: "Leaderboard history",
    toScores: "Back to results", close: "Close dialog", refresh: "Refresh", loading: "Loading results…",
    unavailable: "This service does not provide unified results. You can check leaderboard history.",
    readError: "Couldn't load results. Refresh to retry.", readDenied: "Results access denied. Check your signed-in account.",
    empty: "No results available.", noMatch: "No matching results.",
    benchmark: "Benchmark", score: "Score", scope: "Dataset coverage", time: "Date", type: "Result type",
    finished: "Finished", processed: "Processed", coverage: "Selected / dataset", availableScope: "Available / dataset", unscored: "Unscored",
    unsubmitted: "Not submitted", pendingScore: "Pending score", pendingHuman: "Awaiting human review", humanReview: "Human review",
    all: "All", filter: "Filter by benchmark", scored: "Passed / graded cases", delivered: "Submitted", errors: "Errors",
    perQuestionPassRate: "Per-question pass rate", memoryMetrics: { exact_match: "Exact match", substring_exact_match: "Substring match" },
    calls: "Model calls", unknown: "Unavailable", version: "Revision", origin: "Source", state: "Run status", model: "Model", metric: "Metric",
    status: { running: "Running", cancelling: "Stopping", completed: "Completed", cancelled: "Cancelled", failed: "Failed", interrupted: "Interrupted" },
    kind: { task: "Task score", component: "Component check", pending: "Awaiting score", human: "Human review", offline: "Offline validation" },
    source: { local: "Local run", formal: "Formal history", offline: "Offline history", imported: "Imported · Unsigned" },
    chooseSuite: "Select a benchmark", dataset: "Dataset", chooseDataset: "Select data", noDataset: "None selected",
    download: "Get data", homepage: "Source page", chooseOutput: "Change folder", defaultOutput: "Default folder", useDefault: "Use default", output: "Save to",
    startAt: "Start from case", count: "Cases to run", allCases: "All available", review: "Review run", inspect: "Check data",
    checking: "Checking…", blockedSuite: "This benchmark is unavailable. Try another.", inspectBlocked: "Check dependencies or reselect the data.",
    noDatasetCases: "No evaluation cases found. Check the selected folder.", gaiaDataset: "Select an authorized GAIA validation set.",
    simulatorRequirements: {
      appworld: "Set up local AppWorld and its scoring manifest.",
      "gaia2-cli": "Set up the isolated Gaia2 environment and scenario clock.",
      miulife: "Install Node.js on this computer.",
      tau2: "Set up the tau2 simulator environment.",
      pare: "Set up the PARE simulator environment.",
      halo: "Set up the HALO simulator environment.",
    },
    confirmDownload: "Confirm download", downloadTitle: "Get evaluation data", destination: "Select destination", publicSource: "Download source",
    expectedSize: "Size", downloadPending: "Downloading…", authorizeDownload: "Allow download from this source to the selected folder",
    confirmStart: "Start evaluation", retryStart: "Retry start", startPending: "Starting…", maxCalls: "Call limit",
    knownPending: (count: number) => `${countText(count)} ${count === 1 ? "case needs" : "cases need"} separate scoring`,
    paid: (host: string) => `Allow sending the selected evaluation material to ${host}. Calls may incur charges.`,
    sqlFailed: (n: number) => `SQL compilation failed for ${countText(n)} ${n === 1 ? "case" : "cases"}. Task scoring skipped.`,
    accountModel: "Account model", configuredModel: "Deployment model", noModel: "Set up gpt-6.2-sol in Settings → Models.",
    evaluationModel: "Evaluation model", effort: "Reasoning effort", levels: ["Low", "Medium", "High"], chooseModel: "Select model",
    missingProfile: "Save a supported profile in Settings → Models.", missingRange: "Use a valid start and count within the available range.",
    gaia2Partition: "Task partition", gaia2Folder: "Select the gaia2-cli dataset with hf/data and check the selected partition.", needDataset: "Choose a dataset first.",
    back: "Back", cancel: "Cancel run", open: "View run", reveal: "Open results folder",
    retry: "Retry", requestError: "The action could not be completed. Try again.", rejected: "Local evaluation is not authorized. Reopen the desktop app and check your account.",
    invalid: "This folder or plan expired. Select or check the data again.", startUnknown: "No start receipt. You can retry the same plan.",
  },
} as const;
export type WorkbenchCopy = (typeof workbenchCopy)[keyof typeof workbenchCopy];

const countFormat = new Intl.NumberFormat();
const scoreFormat = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });

export function countText(value: number | null | undefined) {
  return isCount(value) ? countFormat.format(value) : "—";
}

function isCount(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0;
}

export function score(row: Row) {
  if (row.kind !== "task" && row.kind !== "component") return null;
  if (!isCount(row.passed) || !isCount(row.graded) || row.graded === 0 || row.passed > row.graded
      || (isCount(row.submitted) && row.graded > row.submitted)
      || (isCount(row.planned) && row.graded > row.planned)) return null;
  return scoreFormat.format(row.passed / row.graded);
}

export function memoryMetricBreakdown(row: Row) {
  if (row.suite !== "memoryagentbench" || !row.metrics || score(row) === null) return [];
  const breakdown: (MetricCount & { metric: MemoryMetric })[] = [];
  let graded = 0;
  let passed = 0;
  for (const metric of memoryMetrics) {
    const counts = row.metrics[metric];
    if (counts === undefined) continue;
    if (!counts || !isCount(counts.graded) || !isCount(counts.passed) || counts.graded === 0 || counts.passed > counts.graded) return [];
    graded += counts.graded;
    passed += counts.passed;
    breakdown.push({ metric, graded: counts.graded, passed: counts.passed });
  }
  return Object.keys(row.metrics).length === breakdown.length && graded === row.graded && passed === row.passed ? breakdown : [];
}

export function scoreNotes(row: Row, t: WorkbenchCopy, hasScore: boolean) {
  if (row.submitted === 0) return [t.unsubmitted];
  if (!isCount(row.submitted) || !isCount(row.graded) || row.graded > row.submitted
    || (isCount(row.planned) && row.submitted > row.planned)) return hasScore ? [] : [t.unscored];
  const ungraded = row.submitted - row.graded;
  const failed = row.suite === "spider2" && row.kind === "task" && isCount(row.sql_compile_failed)
    && row.sql_compile_failed <= ungraded ? row.sql_compile_failed : 0;
  const pending = row.kind === "offline" ? 0 : ungraded - failed;
  const missing = isCount(row.planned) ? row.planned - row.submitted : 0;
  const label = row.kind === "human" ? t.pendingHuman : t.pendingScore;
  const partial = row.graded > 0 || missing > 0 || failed > 0;
  const notes = pending > 0 ? [partial ? label + " " + countText(pending) : label]
    : hasScore || failed ? [] : [t.unscored];
  if (failed) notes.push(t.sqlFailed(failed));
  if (missing) notes.push(t.unsubmitted + " " + countText(missing));
  return notes;
}

export function pair(a: number, b: number | null) {
  return countText(a) + " / " + countText(b);
}

export function displayName(value: string | null | undefined, fallback = "—") {
  if (!value || /[\r\n]|(?:^|\s)(?:[A-Za-z]:[\\/]|[\\/])|:\/\//.test(value)) return fallback;
  return value.slice(0, 180);
}

const pendingPlanKey = (account: string) => "dara-workbench-pending:" + account;

export function knownPendingCount(plan: Plan) {
  const count = plan.known_pending;
  if ((plan.kind === "task" || plan.kind === "component")
    && isCount(count) && isCount(plan.planned) && count > 0 && count < plan.planned) return count;
}

export function hasDestination(plan: Plan) {
  return typeof plan.recipient === "string" && /^[a-z0-9._:-]{1,253}$/i.test(plan.recipient)
    && isCount(plan.offset) && isCount(plan.planned) && plan.planned > 0 && plan.offset + plan.planned <= plan.total;
}

export function readPendingPlan(account: string): Plan | null {
  try {
    const plan = JSON.parse(sessionStorage.getItem(pendingPlanKey(account)) ?? "null") as Plan | null;
    return plan && typeof plan.plan_id === "string" && typeof plan.suite === "string" && typeof plan.split === "string"
      && typeof plan.model === "string" && typeof plan.output_label === "string"
      && Number.isInteger(plan.total) && Number.isInteger(plan.max_calls) && hasDestination(plan) ? plan : null;
  } catch { return null; }
}

export function writePendingPlan(account: string, plan: Plan | null) {
  try {
    sessionStorage.setItem(pendingPlanKey(account), plan ? JSON.stringify({
      plan_id: plan.plan_id, suite: plan.suite, split: displayName(plan.split), kind: plan.kind,
      planned: plan.planned, total: plan.total, max_calls: plan.max_calls,
      model: displayName(plan.model), effort: displayName(plan.effort), output_label: displayName(plan.output_label),
      model_source: plan.model_source, profile_id: plan.profile_id, recipient: plan.recipient, offset: plan.offset,
      known_pending: knownPendingCount(plan),
    } satisfies Plan) : "null");
  } catch { /* In-memory recovery is still available on this page. */ }
}
