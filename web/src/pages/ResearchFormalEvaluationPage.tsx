import { Fragment, useEffect, useRef, useState } from "react";
import { ChevronRight, Clock3, Play, RefreshCw, Search, X } from "lucide-react";
import { useI18n } from "@/i18n";
import "./research-formal-evaluation.css";
import { Dialog } from "../workspace/components";
import { HarnessError, key, type HarnessClient } from "../workspace/harnessClient";
import { formalEvaluationPath, ResearchEvaluationModes } from "./ResearchEvaluationModes";
import {
  evaluationActive as active, evaluationError, evaluationRunPath,
  type EvaluationRun, useResearchEvaluationRuns,
} from "./useResearchEvaluationRuns";

const runsPath = formalEvaluationPath + "/runs";
const groups = ["data", "memory", "action", "proactive"] as const;
type Group = typeof groups[number];
const scoringScopes = ["task", "component", "review"] as const;
type ScoringScope = typeof scoringScopes[number];
type RunnableFilter = "runnable" | ScoringScope;
type Mode = "graded" | "sample" | "inspect";
type Inputs = "missing" | "partial" | "present" | "unknown";
type Card = { id: string; label: string; description: string; task: string; available: boolean; reason: string | null };
type Benchmark = Card & { group: Group; max_model_calls: number; mode: Mode; inputs: Inputs; assessment_kind?: Assessment["kind"] };
type Catalog = {
  enabled: boolean; reason: string | null; mode: "formal"; model?: string; reasoning_effort?: string;
  max_model_calls?: number; cards: Card[]; benchmarks?: Benchmark[];
  run_limit?: number; runs_remaining?: number;
};
type Assessment = {
  kind: "task" | "component" | "human" | "pending";
  label: string;
  outcome: "passed" | "failed" | "pending";
  detail: string;
};
type Receipt = {
  suite: string;
  mode?: Mode;
  task: string;
  model: string;
  reasoning_effort?: string;
  denominator: number;
  model_calls: number | null;
  elapsed_seconds: number | null;
  submission_sha256: string | null;
  grading: "passed" | "failed" | "ungraded";
  assessment?: Assessment;
  build?: { version: string; revision: string; modified: boolean } | null;
  product_worker?: boolean;
  judge: string | null;
  official_environment: boolean | null;
  recalc_method: string | null;
};
type Run = EvaluationRun & { suite: string; result: Receipt | null };
type Blocker = "account" | "environment" | "materials" | "quota" | "connection";

const copy = {
  zh: {
    title: "正式评测", intro: "选择一项基准，核对材料、评分范围和模型请求上限。",
    group: "基准分组", groupShort: "分组", all: "全部", groups: { data: "数据", memory: "记忆", action: "行动", proactive: "主动服务" },
    matching: (shown: number, total: number) => `显示 ${shown} / ${total} 项`,
    noBenchmarks: "此分组暂无评测任务。",
    search: "搜索基准", searchHint: "基准名称或题号", noMatches: "没有找到匹配的基准。", clearSearch: "清除搜索",
    inputs: { missing: "材料缺失", partial: "材料部分就绪", present: "材料就绪", unknown: "材料状态未知" },
    modes: { graded: "单题评分", sample: "单题样本", inspect: "材料检查" },
    ready: "可运行", blocked: "不可运行", checking: "检查中", task: "单题", caseId: "题号", purpose: "运行用途",
    overview: "评测概览", filterLabels: { runnable: "可启动", task: "整题评分", component: "局部核验", review: "待评" },
    unclassified: (count: number) => `${count} 项评分范围未知`, clearFilter: "清除可启动筛选",
    callsLimit: (limit: number) => `最多 ${limit} 次模型请求`,
    configuredModel: "服务配置的模型",
    choose: "选择一项可运行的基准", paidNote: "提交前需确认",
    noModel: "本次运行的模型请求上限为 0。",
    confirmNoModel: "确认运行", sampleReady: "样本已生成，尚未评分。", inspectionReady: "材料检查已完成，尚未评分。",
    risk: (model: string, limit: number) => `每次最多发起 ${limit} 次 ${model} 付费模型请求。取消或执行失败时，已发出的请求仍可能计费。`,
    tasks: "评测任务", notConnected: "请连接 Harness 服务后运行正式评测。", loading: "正在加载评测任务…",
    unavailable: "正式评测服务暂不可用。", unauthorized: "当前账号未获正式评测授权。",
    disabled: "当前环境未启用正式评测。", cardDisabled: "当前环境不可用。",
    refreshCatalog: "刷新可用状态", viewReceipt: "查看当前回执",
    quota: (remaining: number, limit?: number) => limit === undefined
      ? `本部署累计剩余 ${remaining} 次` : `本部署累计剩余 ${remaining} / ${limit} 次`,
    limitOnly: (limit: number) => `本部署累计上限 ${limit} 次`,
    quotaUsed: "此部署的正式评测额度已用完。",
    blockers: {
      environment: ["需要配置评测服务", "请联系部署管理员启用正式评测并核对运行环境，配置后刷新可用状态。"],
      account: ["当前账号缺少权限", "请联系部署管理员为当前账号开通正式评测权限，或使用已获授权的账号登录。"],
      materials: ["题库材料尚未就绪", "请联系部署管理员补齐经授权的题面、数据或评分材料，完成后刷新可用状态。"],
      quota: ["正式评测额度不足", "请联系部署管理员核对累计上限，调整后刷新可用状态。"],
      connection: ["暂时读不到评测目录", "请检查 Harness 服务连接，恢复后刷新可用状态。"],
    },
    start: "提交正式评测", submitting: "正在提交…", confirm: "确认付费运行", back: "返回",
    history: "正式评测历史", refresh: "刷新正式评测历史", historyLoading: "正在加载运行历史…",
    empty: "暂无正式评测记录。", chooseTask: "查找评测任务",
    receipt: "正式评测回执", waiting: "正在等待运行回执。", reading: "正在读取运行回执…",
    cancel: "取消运行", cancelling: "取消中", failNote: "本次运行尚无有效评分。",
    by: "评分器", calls: "模型请求", callsUnknown: "次数未记录", elapsed: "耗时", environment: "评分环境",
    runVersion: "运行版本", modifiedBuild: "含本地改动",
    official: "官方", local: "本地环境", digest: "提交文件摘要",
    execution: "执行状态", review: "评估结果", executionPath: "执行路径",
    worker: "产品 Worker", noWorker: "未使用产品 Worker",
    assessmentKinds: { task: "单题评分", component: "组件检查", human: "人工评审", pending: "待评估" },
    expected: { task: "预期单题评分", component: "预期局部核验", human: "需人工评审", pending: "需另行评估" },
    assessmentOutcomes: { passed: "通过", failed: "未通过", pending: "待定" },
    taskUnscored: "单题尚未评分。",
    grading: { passed: "评分通过", failed: "评分未通过", ungraded: "未评分" },
    statuses: { queued: "已排队", running: "执行中", completed: "已完成", failed: "执行失败", timed_out: "已超时", cancelled: "已取消" },
    labels: { appworld: "AppWorld", sheet: "SpreadsheetBench" },
  },
  en: {
    title: "Formal evaluation", intro: "Choose a benchmark and review its inputs, assessment scope, and model request limit.",
    group: "Benchmark group", groupShort: "Group", all: "All", groups: { data: "Data", memory: "Memory", action: "Action", proactive: "Proactive" },
    matching: (shown: number, total: number) => `${shown} of ${total} benchmarks`,
    noBenchmarks: "No tasks in this group.",
    search: "Search benchmarks", searchHint: "Benchmark name or task ID", noMatches: "No benchmarks match your search.", clearSearch: "Clear search",
    inputs: { missing: "Inputs missing", partial: "Partial inputs", present: "Inputs present", unknown: "Input status unknown" },
    modes: { graded: "Single-task scoring", sample: "Single-task sample", inspect: "Input inspection" },
    ready: "Can run", blocked: "Cannot run", checking: "Checking", task: "Task", caseId: "Task ID", purpose: "Run purpose",
    overview: "Benchmark overview", filterLabels: { runnable: "Runnable", task: "Task scoring", component: "Component check", review: "Needs review" },
    unclassified: (count: number) => `${count} with unknown assessment scope`, clearFilter: "Clear runnable filter",
    callsLimit: (limit: number) => `Up to ${limit} model requests`,
    configuredModel: "the configured model",
    choose: "Choose a benchmark that can run", paidNote: "Confirmation required",
    noModel: "This run has a limit of 0 model requests.",
    confirmNoModel: "Confirm run", sampleReady: "Sample generated. No score is available.", inspectionReady: "Input inspection completed. No score is available.",
    risk: (model: string, limit: number) => `Each run can make up to ${limit} paid ${model} requests. Requests already sent may incur charges after cancellation or failure.`,
    tasks: "Benchmark tasks", notConnected: "Connect to a Harness service to run formal evaluations.", loading: "Loading benchmark tasks…",
    unavailable: "The formal evaluation service is temporarily unavailable.", unauthorized: "This account is not authorized for formal evaluation.",
    disabled: "Formal evaluation is disabled in this environment.", cardDisabled: "Unavailable in this environment.",
    refreshCatalog: "Refresh availability", viewReceipt: "View current receipt",
    quota: (remaining: number, limit?: number) => limit === undefined
      ? `${remaining} submissions left for this deployment` : `${remaining} of ${limit} submissions left for this deployment`,
    limitOnly: (limit: number) => `Deployment limit: ${limit} submissions`,
    quotaUsed: "This deployment has used its formal evaluation allowance.",
    blockers: {
      environment: ["Evaluation service needs setup", "Ask your deployment administrator to enable formal evaluation and check its runtime, then refresh availability."],
      account: ["Account access required", "Ask your deployment administrator to grant access, or sign in with an authorized account."],
      materials: ["Benchmark inputs needed", "Ask your deployment administrator to add the authorized tasks, data or scoring materials, then refresh availability."],
      quota: ["Formal evaluation allowance reached", "Ask your deployment administrator to review the cumulative limit, then refresh availability."],
      connection: ["Could not load the evaluation catalog", "Check the Harness connection, then refresh availability."],
    },
    start: "Submit formal evaluation", submitting: "Submitting…", confirm: "Confirm paid run", back: "Back",
    history: "Formal evaluation history", refresh: "Refresh formal evaluation history", historyLoading: "Loading run history…",
    empty: "There are no formal evaluation runs for this account.", chooseTask: "Find a benchmark", receipt: "Formal evaluation receipt",
    waiting: "Waiting for the run receipt.", reading: "Loading the run receipt…",
    cancel: "Cancel run", cancelling: "Cancelling", failNote: "No valid score is available for this run.",
    by: "Judge", calls: "Model requests", callsUnknown: "Count not recorded", elapsed: "Duration", environment: "Grading environment",
    runVersion: "Run version", modifiedBuild: "Includes local changes",
    official: "Official", local: "Local environment", digest: "Submission digest",
    execution: "Execution status", review: "Assessment result", executionPath: "Execution path",
    worker: "Product Worker", noWorker: "Product Worker not used",
    assessmentKinds: { task: "Task scoring", component: "Component check", human: "Human review", pending: "Assessment pending" },
    expected: { task: "Task scoring expected", component: "Component check expected", human: "Human review required", pending: "Separate assessment needed" },
    assessmentOutcomes: { passed: "Passed", failed: "Did not pass", pending: "Pending" },
    taskUnscored: "The task has no score yet.",
    grading: { passed: "Passed", failed: "Did not pass", ungraded: "Not scored" },
    statuses: { queued: "Queued", running: "Running", completed: "Completed", failed: "Execution failed", timed_out: "Timed out", cancelled: "Cancelled" },
    labels: { appworld: "AppWorld", sheet: "SpreadsheetBench" },
  },
};

function scoringScope(kind?: Assessment["kind"]): ScoringScope | undefined {
  if (kind === "human" || kind === "pending") return "review";
  if (kind === "task" || kind === "component") return kind;
}

function taskIdentifier(task: string) {
  return <bdi>{task.split(/(?<=[_/.:-])/).map((part, index) =>
    <Fragment key={index}>{index > 0 && <wbr />}{part}</Fragment>)}</bdi>;
}

function catalogBenchmarks(catalog: Catalog): Benchmark[] {
  const cards: Benchmark[] = catalog.benchmarks ?? catalog.cards.map(card => ({
    ...card, group: card.id === "appworld" ? "action" : "data",
    mode: "graded", inputs: "unknown", max_model_calls: catalog.max_model_calls ?? 2,
  }));
  const seen = new Set<string>();
  return cards.filter(card => {
    if (seen.has(card.id)) return false;
    seen.add(card.id);
    return true;
  });
}

function blockerForReason(reason: string): "account" | "materials" | "environment" {
  // Older servers provide only a localized reason. Account access and access to benchmark inputs are separate.
  if (/(?:账号|账户|account).{0,18}(?:未获.{0,8}授权|无权|没有权限|not authorized|does not have access|unauthorized)/i.test(reason)) return "account";
  if (/输入材料|评测数据|题库材料|评分素材|授权的.{0,24}题目|(?:missing|requires?) (?:benchmark|task|scoring|authorized) (?:inputs?|materials?|data|tasks?)/i.test(reason)) {
    return "materials";
  }
  return "environment";
}

function reasonText(value?: string | null) {
  return value?.trim().replace(/[。.!！]+$/, "") ?? "";
}

function reportedCount(value?: number) {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}

function storageKey(account: string, suite: string) {
  return `dara-formal-pending:${encodeURIComponent(account)}:${encodeURIComponent(suite)}`;
}

function storedRequest(account: string, suite: string) {
  try {
    const saved = sessionStorage.getItem(storageKey(account, suite));
    if (saved && /^[a-f0-9-]{36}$/i.test(saved)) return saved;
  } catch { /* Memory retains the key for clients with unavailable session storage. */ }
}

export default function ResearchFormalEvaluationPage({ account, client }: { account: string; client?: HarnessClient }) {
  const { locale } = useI18n();
  const t = copy[locale];
  const [catalogRead, setCatalogRead] = useState(0);
  const [snapshot, setSnapshot] = useState<{
    client: HarnessClient; catalogRead: number; reload: number; value?: Catalog; error?: "account" | "connection";
  }>();
  const refreshCatalog = () => setCatalogRead(value => value + 1);
  const [group, setGroup] = useState<Group | "all">("all");
  const [query, setQuery] = useState("");
  const [runnableFilter, setRunnableFilter] = useState<RunnableFilter>();
  const [chosen, setChosen] = useState<string>();
  const [confirming, setConfirming] = useState<string>();
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState("");
  const action = useRef<AbortController | null>(null);
  const search = useRef<HTMLInputElement>(null);
  const taskHeading = useRef<HTMLHeadingElement>(null);
  const receiptPanel = useRef<HTMLElement>(null);
  // A null entry means the request is settled, even if storage still holds its old key.
  const pending = useRef(new Map<string, string | null>());
  const { runs, selected, reload, historyError, detailError, detailsLoaded, record, open, refresh } =
    useResearchEvaluationRuns<Run>(client, runsPath, t.unavailable);

  useEffect(() => () => action.current?.abort(), [client]);

  useEffect(() => {
    if (!client) return;
    const controller = new AbortController();
    const { signal } = controller;
    void client.get<Catalog>(formalEvaluationPath + "/catalog", signal).then(value => {
      if (signal.aborted) return;
      if (value.mode !== "formal") throw new Error("unexpected catalog");
      setSnapshot({ client, catalogRead, reload, value });
    }).catch(error => {
      if (!signal.aborted) setSnapshot(previous => ({
        client, catalogRead, reload, value: previous?.client === client ? previous.value : undefined,
        error: error instanceof HarnessError && error.status === 403 ? "account" : "connection",
      }));
    });
    return () => controller.abort();
  }, [client, catalogRead, reload]);

  const currentCatalog = snapshot?.client === client ? snapshot : undefined;
  const checking = Boolean(client && (currentCatalog?.catalogRead !== catalogRead || currentCatalog?.reload !== reload));
  const catalog = currentCatalog?.value;
  const catalogError = currentCatalog?.error;
  const remaining = reportedCount(catalog?.runs_remaining);
  const limit = reportedCount(catalog?.run_limit);

  const cards = catalog && catalogBenchmarks(catalog);
  const ready = Boolean(client && catalog?.enabled && remaining !== 0 && !catalogError && !checking);
  const runnableCards = ready ? cards?.filter(card => card.available) ?? [] : [];
  const counts = { task: 0, component: 0, review: 0 };
  let unclassified = 0;
  for (const card of runnableCards) {
    const scope = scoringScope(card.assessment_kind);
    if (scope) counts[scope]++;
    else unclassified++;
  }
  const hasScopes = cards?.some(card => Boolean(scoringScope(card.assessment_kind)));
  const searchWords = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const visibleCards = cards?.filter(card => (group === "all" || card.group === group) &&
    (!runnableFilter || card.available && (runnableFilter === "runnable" || runnableFilter === scoringScope(card.assessment_kind))) &&
    searchWords.every(word => [card.label, card.task, card.id].some(value => value.toLowerCase().includes(word))));
  const modelInfo = [catalog?.model || t.configuredModel, catalog?.reasoning_effort].filter(Boolean).join(" · ");
  const globalReason = catalog?.reason?.trim() || "";
  const firstReason = cards?.[0]?.reason;
  const commonReason = firstReason && cards?.every(card => !card.available && reasonText(card.reason) === reasonText(firstReason))
    ? firstReason : "";
  let blocker: Blocker | undefined;
  let availabilityReason = "";
  if (!checking && catalogError) {
    blocker = catalogError;
    availabilityReason = catalogError === "account" ? t.unauthorized : t.unavailable;
  } else if (!checking && catalog && !ready) {
    const dependencySummary = !globalReason || globalReason === "正式评测依赖尚未就绪。";
    availabilityReason = (dependencySummary ? commonReason || globalReason : globalReason) || t.disabled;
    if (remaining === 0) {
      blocker = "quota";
      availabilityReason = globalReason || t.quotaUsed;
    } else {
      const onlyMissingInputs = cards?.length && cards.every(card => blockerForReason(card.reason ?? "") === "materials");
      blocker = dependencySummary && onlyMissingInputs ? "materials" : blockerForReason(availabilityReason);
    }
  }
  const sharedReason = reasonText(availabilityReason);
  const picked = visibleCards?.find(card => card.id === chosen && card.available);
  const confirmation = cards?.find(card => card.id === confirming && card.available);
  const label = (suite: string) => cards?.find(card => card.id === suite)?.label
    ?? (suite === "appworld" || suite === "sheet" ? t.labels[suite] : suite);
  const status = (run: Run) => active(run) && run.cancel_requested ? t.cancelling : t.statuses[run.status];

  function rememberRequest(suite: string, idempotency: string | null) {
    pending.current.set(suite, idempotency);
    const name = storageKey(account, suite);
    if (idempotency === null) {
      try { sessionStorage.removeItem(name); return; }
      catch { /* Overwrite the old key below if removal alone is blocked. */ }
    }
    try { sessionStorage.setItem(name, idempotency ?? ""); }
    catch { /* The in-memory entry remains authoritative on this page. */ }
  }

  async function submit(suite: string) {
    // The only paid POST starts from the confirmation for this specific task.
    if (!client || !ready || action.current || confirmation?.id !== suite) return;
    const controller = new AbortController();
    action.current = controller;
    const previous = pending.current.has(suite) ? pending.current.get(suite) : storedRequest(account, suite);
    const idempotency = previous ?? key();
    rememberRequest(suite, idempotency);
    setConfirming(undefined);
    setBusy("submit");
    setActionError("");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const run = await client.write<Run>(runsPath, "POST", { suite, confirm_paid: true }, idempotency, signal);
      if (controller.signal.aborted) return;
      rememberRequest(suite, null);
      setChosen(undefined);
      record(run, true);
      if (remaining !== undefined) refreshCatalog();
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof HarnessError && error.status === 409) rememberRequest(suite, null);
      if (error instanceof HarnessError && (error.status === 403 || error.status === 409 || error.status === 429)) refreshCatalog();
      setActionError(evaluationError(error, t.unavailable));
    } finally {
      if (action.current === controller) {
        action.current = null;
        if (!controller.signal.aborted) setBusy("");
      }
    }
  }

  async function cancel(run: Run) {
    if (!client || action.current || !active(run) || run.cancel_requested) return;
    const controller = new AbortController();
    action.current = controller;
    setBusy(run.id);
    setActionError("");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const next = await client.write<Run>(evaluationRunPath(runsPath, run.id) + "/cancel", "POST", undefined, undefined, signal);
      if (!controller.signal.aborted) record(next);
    } catch (error) {
      if (!controller.signal.aborted) setActionError(evaluationError(error, t.unavailable));
    } finally {
      if (action.current === controller) {
        action.current = null;
        if (!controller.signal.aborted) setBusy("");
      }
    }
  }

  const formatTime = (iso: string) => new Date(iso).toLocaleString(locale === "zh" ? "zh-CN" : "en-US", {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const receipt = selected?.result;
  const terminal = selected && !active(selected);
  const reading = terminal && !receipt && !detailsLoaded && detailError?.id !== selected.id;
  const reportedAssessment = terminal ? receipt?.assessment : undefined;
  const completed = selected?.status === "completed";
  // A whole-task verdict must match the recorded grade for a completed run.
  const assessment: Assessment | undefined = reportedAssessment?.kind === "task" && reportedAssessment.outcome !== "pending"
    && (!completed || reportedAssessment.outcome !== receipt?.grading)
    ? { kind: "task", outcome: "pending", label: "", detail: "" } : reportedAssessment;
  const legacyGrade = completed && !assessment ? receipt?.grading : undefined;
  const ungraded = terminal && !assessment && !reading && (!legacyGrade || legacyGrade === "ungraded");
  const completedUngraded = completed && receipt?.grading === "ungraded";
  const taskScored = assessment ? assessment.kind === "task" && assessment.outcome !== "pending"
    : legacyGrade === "passed" || legacyGrade === "failed";
  const build = receipt?.build;
  const version = typeof build?.version === "string" && build.version.trim();
  const revision = typeof build?.revision === "string" && build.revision.trim();
  const modelCalls = reportedCount(receipt?.model_calls ?? undefined);
  const model = [receipt?.model, receipt?.reasoning_effort].filter(Boolean).join(" · ");
  const confirmRun = confirmation?.max_model_calls === 0 ? t.confirmNoModel : t.confirm;
  const quota = remaining !== undefined ? t.quota(remaining, limit) : limit !== undefined ? t.limitOnly(limit) : undefined;
  const focusSearch = () => search.current?.focus();
  function filterRunnable(next: RunnableFilter) {
    if (runnableFilter === next) setRunnableFilter(undefined);
    else {
      setRunnableFilter(next);
      setGroup("all");
      setQuery("");
    }
    taskHeading.current?.focus();
  }
  const openReceipt = (id: string) => {
    open(id);
    receiptPanel.current?.focus();
  };
  const confirmationExpected = confirmation?.assessment_kind && t.expected[confirmation.assessment_kind];

  return <section className="dara-evaluation dara-formal-evaluation" lang={locale === "zh" ? "zh-CN" : "en"}
    aria-labelledby="dara-formal-heading">
    <header className="dara-evaluation-intro dara-formal-intro">
      <h1 id="dara-formal-heading">{t.title}</h1>
      <ResearchEvaluationModes />
      <p>{t.intro}</p>
    </header>
    <div className="dara-evaluation-grid dara-formal-grid">
      {!!cards?.length && !catalogError && <section className="dara-evaluation-panel dara-formal-overview" aria-labelledby="dara-formal-overview">
        <h2 id="dara-formal-overview">{t.overview}</h2>
        {checking ? <p>{t.checking}</p> : <>
          <button type="button" className="dara-formal-overview-total" aria-pressed={runnableFilter === "runnable"}
            disabled={!runnableCards.length} onClick={() => filterRunnable("runnable")}>
            <span>{t.filterLabels.runnable}</span><strong>{runnableCards.length}</strong>
          </button>
          {hasScopes && <div className="dara-formal-overview-scopes">
            {scoringScopes.map(scope => <button key={scope} type="button" aria-pressed={runnableFilter === scope}
              disabled={!counts[scope]} onClick={() => filterRunnable(scope)}>
              <span>{t.filterLabels[scope]}</span><strong>{counts[scope]}</strong>
            </button>)}
          </div>}
          {hasScopes && unclassified > 0 && <small>{t.unclassified(unclassified)}</small>}
        </>}
      </section>}
      <section className="dara-evaluation-panel dara-formal-tasks" aria-labelledby="dara-formal-tasks">
        <div className="dara-evaluation-header">
          <h2 ref={taskHeading} id="dara-formal-tasks" tabIndex={-1}>{t.tasks}</h2>
          {client && <button type="button" className="dara-evaluation-button" disabled={checking}
            onClick={refreshCatalog}><RefreshCw size={15} aria-hidden="true" />{t.refreshCatalog}</button>}
        </div>
        {!client && <p role="status">{t.notConnected}</p>}
        {checking && <p role="status">{t.loading}</p>}
        {blocker && <section className="dara-formal-check" aria-label={t.blockers[blocker][0]} role={catalogError ? "alert" : "status"}>
          <strong>{t.blockers[blocker][0]}</strong>
          <p>{availabilityReason}</p>
          <p>{t.blockers[blocker][1]}</p>
        </section>}
        {cards && visibleCards && <div className="dara-formal-filter">
          <label className="dara-formal-search">
            <Search size={15} aria-hidden="true" />
            <input ref={search} type="search" aria-label={t.search} placeholder={t.searchHint} value={query}
              onChange={event => setQuery(event.target.value)} />
          </label>
          {catalog?.benchmarks && <label className="dara-formal-group">{t.groupShort}<select value={group} aria-label={t.group} onChange={event => {
            setGroup(event.target.value as Group | "all");
            setChosen(undefined);
          }}>
            <option value="all">{t.all}</option>
            {groups.map(value => <option value={value} key={value}>{t.groups[value]}</option>)}
          </select></label>}
          <small role="status">{t.matching(visibleCards.length, cards.length)}</small>
          {runnableFilter && <button className="dara-formal-clear-filter" type="button" aria-label={t.clearFilter}
            onClick={() => { setRunnableFilter(undefined); taskHeading.current?.focus(); }}>
            {t.filterLabels[runnableFilter]}<X size={13} aria-hidden="true" />
          </button>}
        </div>}
        <div className="dara-formal-start">
          <div className="dara-formal-start-info">
            {ready && picked ? <><strong>{picked.label}</strong><small>{t.callsLimit(picked.max_model_calls)} · {t.paidNote}</small></>
              : ready && <small>{t.choose}</small>}
            {!checking && !catalogError && quota && <small className="dara-formal-quota">{quota}</small>}
          </div>
          <div className="dara-formal-start-actions">
            <button type="button" className="dara-evaluation-button dara-evaluation-primary" disabled={!ready || !picked || Boolean(busy)}
              onClick={() => { if (ready && picked && !busy) setConfirming(picked.id); }}>
              <Play size={14} aria-hidden="true" />{busy === "submit" ? t.submitting : t.start}
            </button>
            {selected && <a className="dara-evaluation-link" href="#dara-formal-receipt"
              onClick={event => { event.preventDefault(); receiptPanel.current?.focus(); }}>{t.viewReceipt}</a>}
          </div>
        </div>
        {actionError && reasonText(actionError) !== sharedReason && <p className="dara-evaluation-error" role="alert">{actionError}</p>}
        {visibleCards?.length === 0 && <div className="dara-formal-empty">
          <p>{searchWords.length || runnableFilter ? t.noMatches : t.noBenchmarks}</p>
          {searchWords.length > 0 && <button className="dara-evaluation-button" type="button"
            onClick={() => { setQuery(""); focusSearch(); }}>{t.clearSearch}</button>}
        </div>}
        {!!visibleCards?.length && <div className="dara-evaluation-cards dara-formal-cards" role="radiogroup" aria-label={t.tasks}>
          {visibleCards.map(card => {
            const canRun = ready && card.available;
            const reason = card.reason?.trim();
            const expected = card.assessment_kind && t.expected[card.assessment_kind];
            const showReason = !checking && !catalogError && !card.available
              && (reason ? reasonText(reason) !== sharedReason : ready);
            return <label className="dara-evaluation-card dara-formal-card" key={card.id}>
              <input type="radio" name="dara-formal-suite" checked={canRun && chosen === card.id} onChange={() => setChosen(card.id)}
                disabled={!canRun || Boolean(busy)} />
              <span className="dara-formal-card-body">
                <span className="dara-formal-card-head"><strong>{card.label}</strong>
                  <span className="dara-formal-availability" data-ready={canRun}>{checking ? t.checking : canRun ? t.ready : t.blocked}</span>
                </span>
                {card.description && <span className="dara-formal-card-description">{card.description}</span>}
                <small className="dara-formal-card-meta">
                  <span className={expected ? "dara-formal-expected" : undefined}>{expected || t.modes[card.mode]}</span>
                  <span data-inputs={card.inputs}>{t.inputs[card.inputs]}</span><span>{t.callsLimit(card.max_model_calls)}</span>
                </small>
                <small className="dara-formal-task-id">
                  <span>{expected ? t.caseId : t.task}</span>{" "}{taskIdentifier(card.task)}
                </small>
                {showReason && <small className="dara-formal-reason">{reason || t.cardDisabled}</small>}
              </span>
            </label>;
          })}
        </div>}
      </section>
      <div className="dara-evaluation-runs dara-formal-runs">
        <section className="dara-evaluation-panel" aria-labelledby="dara-formal-history">
          <div className="dara-evaluation-header">
            <h2 id="dara-formal-history">{t.history}</h2>
            {client && <button type="button" className="dara-evaluation-button" onClick={refresh} aria-label={t.refresh} title={t.refresh}>
              <RefreshCw size={15} aria-hidden="true" />
            </button>}
          </div>
          {historyError && <p role="alert">{historyError}</p>}
          {client && !runs && !historyError && <p role="status">{t.historyLoading}</p>}
          {runs?.length === 0 && <div className="dara-formal-empty">
            <p>{t.empty}</p>
            {!!cards?.length && <button type="button" className="dara-evaluation-button" onClick={focusSearch}>{t.chooseTask}</button>}
          </div>}
          {client && !!runs?.length && <ul className="dara-evaluation-history">
            {runs.map(run => <li key={run.id}>
              <button type="button" aria-pressed={selected?.id === run.id} onClick={() => openReceipt(run.id)}>
                <Clock3 size={15} aria-hidden="true" />
                <span><strong>{label(run.suite)}</strong>
                  <small><time dateTime={run.created_at}>{formatTime(run.created_at)}</time> · {status(run)}</small>
                </span>
                <ChevronRight size={16} aria-hidden="true" />
              </button>
            </li>)}
          </ul>}
        </section>
        {selected && <section ref={receiptPanel} tabIndex={-1} className="dara-evaluation-panel dara-formal-receipt"
          aria-labelledby="dara-formal-receipt">
          <div className="dara-evaluation-header">
            <h2 id="dara-formal-receipt">{t.receipt}</h2>
            <span className="dara-formal-execution" aria-live="polite">{t.execution}<strong>{status(selected)}</strong></span>
          </div>
          <p className="dara-formal-receipt-text">{label(selected.suite)}{receipt && <> · {taskIdentifier(receipt.task)}</>}</p>
          {selected.problem && <p className="dara-evaluation-error dara-formal-receipt-text">{selected.problem}</p>}
          {detailError?.id === selected.id && <p role="alert" className="dara-evaluation-error">{detailError.message}</p>}
          {active(selected) && <p>{t.waiting}</p>}
          {reading && <p role="status">{t.reading}</p>}
          {ungraded && <div aria-live="polite"><strong>{t.grading.ungraded}</strong>
            <p>{completedUngraded ? receipt.mode === "inspect" ? t.inspectionReady : t.sampleReady : t.failNote}</p>
          </div>}
          {assessment && <section className="dara-formal-assessment" aria-label={t.review} aria-live="polite">
            <div className="dara-formal-assessment-head">
              <h3>{t.assessmentKinds[assessment.kind]}</h3>
              <span data-outcome={assessment.outcome}>{t.assessmentOutcomes[assessment.outcome]}</span>
            </div>
            {assessment.label && <strong className="dara-formal-receipt-text">{assessment.label}</strong>}
            {assessment.detail && <p className="dara-formal-receipt-text">{assessment.detail}</p>}
            {!taskScored && <small>{t.taskUnscored}</small>}
          </section>}
          {(legacyGrade === "passed" || legacyGrade === "failed") && <strong className="dara-evaluation-grade" data-grade={legacyGrade} aria-live="polite">
            {t.grading[legacyGrade]}
          </strong>}
          {receipt && <dl className="dara-evaluation-metrics">
            {version && revision && <div><dt>{t.runVersion}</dt>
              <dd><bdi>{version} · {revision}</bdi>{build?.modified === true && <small className="dara-formal-build-note">{t.modifiedBuild}</small>}</dd>
            </div>}
            {receipt.mode && <div><dt>{t.purpose}</dt><dd>{t.modes[receipt.mode]}</dd></div>}
            {typeof receipt.product_worker === "boolean" && <div><dt>{t.executionPath}</dt>
              <dd>{receipt.product_worker ? t.worker : t.noWorker}</dd>
            </div>}
            {taskScored && receipt.judge && <div><dt>{t.by}</dt><dd>{receipt.judge}</dd></div>}
            {taskScored && (receipt.official_environment != null || receipt.recalc_method) && <div><dt>{t.environment}</dt>
              <dd>{receipt.official_environment == null ? "" : receipt.official_environment ? t.official : t.local}
                {receipt.official_environment != null && receipt.recalc_method && " · "}{receipt.recalc_method}</dd></div>}
            <div><dt>{t.calls}</dt><dd>{modelCalls ?? t.callsUnknown}{model && <> · {model}</>}</dd></div>
            {receipt.elapsed_seconds != null && <div><dt>{t.elapsed}</dt><dd>{receipt.elapsed_seconds} s</dd></div>}
          </dl>}
          {receipt?.submission_sha256 && <details className="dara-evaluation-digest">
            <summary>{t.digest}</summary><p><code>SHA-256 {receipt.submission_sha256}</code></p>
          </details>}
          {client && active(selected) && !selected.cancel_requested && <button className="dara-evaluation-button" type="button"
            disabled={Boolean(busy)} onClick={() => void cancel(selected)}>{t.cancel}</button>}
        </section>}
      </div>
    </div>
    {ready && confirmation && <Dialog title={confirmRun} className="dara-formal-confirm" close={() => setConfirming(undefined)}>
      <div className="dara-dialog-form">
        <div className="dara-formal-confirm-task">
          <strong>{confirmation.label}</strong>
          <p>{confirmationExpected ? t.caseId : t.task} {taskIdentifier(confirmation.task)} · <span>
            {confirmationExpected || t.modes[confirmation.mode]}
          </span></p>
        </div>
        <p>{confirmation.max_model_calls === 0 ? t.noModel : t.risk(modelInfo, confirmation.max_model_calls)}</p>
        <footer>
          <button type="button" className="dara-secondary" autoFocus onClick={() => setConfirming(undefined)}>{t.back}</button>
          <button type="button" className="dara-primary" onClick={() => void submit(confirmation.id)}>{confirmRun}</button>
        </footer>
      </div>
    </Dialog>}
  </section>;
}
