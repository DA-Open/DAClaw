import { useEffect, useRef, useState } from "react";
import { ChevronRight, Clock3, Play, RefreshCw, TriangleAlert } from "lucide-react";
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
type Mode = "graded" | "sample" | "inspect";
type Inputs = "missing" | "partial" | "present" | "unknown";
type Card = { id: string; label: string; description: string; task: string; available: boolean; reason: string | null };
type Benchmark = Card & { group: Group; max_model_calls: number; mode: Mode; inputs: Inputs };
type Catalog = {
  enabled: boolean; reason: string | null; mode: "formal"; model?: string; reasoning_effort?: string;
  max_model_calls?: number; cards: Card[]; benchmarks?: Benchmark[];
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
  product_worker?: boolean;
  judge: string | null;
  official_environment: boolean | null;
  recalc_method: string | null;
};
type Run = EvaluationRun & { suite: string; result: Receipt | null };

const copy = {
  zh: {
    title: "正式评测", intro: "按基准选择单题。每项标明本次是评分、生成样本，还是检查材料。",
    group: "基准分组", all: "全部", groups: { data: "数据", memory: "记忆", action: "行动", proactive: "主动服务" },
    matching: (shown: number, total: number) => `显示 ${shown} / ${total} 项`,
    noBenchmarks: "此分组暂无评测任务。",
    inputs: { missing: "材料缺失", partial: "材料部分就绪", present: "材料就绪", unknown: "材料状态未知" },
    modes: { graded: "单题评分", sample: "单题样本", inspect: "材料检查" },
    ready: "可运行", blocked: "不可运行", task: "单题", purpose: "运行用途",
    callsLimit: (limit: number) => `最多 ${limit} 次模型请求`,
    configuredModel: "服务配置的模型",
    paidNote: "付费请求需确认，具体调用上限见各项基准。",
    noModel: "本次运行的模型请求上限为 0。",
    confirmNoModel: "确认运行", sampleReady: "样本已生成，尚未评分。", inspectionReady: "材料检查已完成，尚未评分。",
    risk: (model: string, limit: number) => `每次最多发起 ${limit} 次 ${model} 付费模型请求。取消或执行失败时，已发出的请求仍可能计费。`,
    tasks: "评测任务", notConnected: "请连接 Harness 服务后运行正式评测。", loading: "正在加载评测任务…",
    unavailable: "正式评测服务暂不可用。", unauthorized: "当前账号未获正式评测授权。",
    disabled: "当前环境未启用正式评测。", cardDisabled: "当前环境不可用。", retry: "重试",
    start: "提交正式评测", submitting: "正在提交…", confirm: "确认付费运行", back: "返回",
    history: "正式评测历史", refresh: "刷新正式评测历史", historyLoading: "正在加载运行历史…",
    empty: "暂无正式评测记录。", receipt: "正式评测回执", waiting: "正在等待运行回执。", reading: "正在读取运行回执…",
    cancel: "取消运行", cancelling: "取消中", failNote: "本次运行尚无有效评分。",
    by: "评分器", calls: "模型请求", elapsed: "耗时", environment: "评分环境",
    official: "官方", local: "本地环境", digest: "提交文件摘要",
    execution: "执行状态", review: "评估结果", executionPath: "执行路径",
    worker: "产品 Worker", noWorker: "未使用产品 Worker",
    assessmentKinds: { task: "单题评分", component: "组件检查", human: "人工评审", pending: "待评估" },
    assessmentOutcomes: { passed: "通过", failed: "未通过", pending: "待定" },
    taskUnscored: "单题尚未评分。",
    grading: { passed: "评分通过", failed: "评分未通过", ungraded: "未评分" },
    statuses: { queued: "已排队", running: "执行中", completed: "已完成", failed: "执行失败", timed_out: "已超时", cancelled: "已取消" },
    labels: { appworld: "AppWorld", sheet: "SpreadsheetBench" },
  },
  en: {
    title: "Formal evaluation", intro: "Choose a single benchmark task. Each entry tells you whether it scores, generates a sample, or checks inputs.",
    group: "Benchmark group", all: "All", groups: { data: "Data", memory: "Memory", action: "Action", proactive: "Proactive" },
    matching: (shown: number, total: number) => `${shown} of ${total} benchmarks`,
    noBenchmarks: "No tasks in this group.",
    inputs: { missing: "Inputs missing", partial: "Partial inputs", present: "Inputs present", unknown: "Input status unknown" },
    modes: { graded: "Single-task scoring", sample: "Single-task sample", inspect: "Input inspection" },
    ready: "Can run", blocked: "Cannot run", task: "Task", purpose: "Run purpose",
    callsLimit: (limit: number) => `Up to ${limit} model requests`,
    configuredModel: "the configured model",
    paidNote: "Paid requests require confirmation. Check each benchmark for its request limit.",
    noModel: "This run has a limit of 0 model requests.",
    confirmNoModel: "Confirm run", sampleReady: "Sample generated. No score is available.", inspectionReady: "Input inspection completed. No score is available.",
    risk: (model: string, limit: number) => `Each run can make up to ${limit} paid ${model} requests. Requests already sent may incur charges after cancellation or failure.`,
    tasks: "Benchmark tasks", notConnected: "Connect to a Harness service to run formal evaluations.", loading: "Loading benchmark tasks…",
    unavailable: "The formal evaluation service is temporarily unavailable.", unauthorized: "This account is not authorized for formal evaluation.",
    disabled: "Formal evaluation is disabled in this environment.", cardDisabled: "Unavailable in this environment.", retry: "Retry",
    start: "Submit formal evaluation", submitting: "Submitting…", confirm: "Confirm paid run", back: "Back",
    history: "Formal evaluation history", refresh: "Refresh formal evaluation history", historyLoading: "Loading run history…",
    empty: "There are no formal evaluation runs for this account.", receipt: "Formal evaluation receipt",
    waiting: "Waiting for the run receipt.", reading: "Loading the run receipt…",
    cancel: "Cancel run", cancelling: "Cancelling", failNote: "No valid score is available for this run.",
    by: "Judge", calls: "Model requests", elapsed: "Duration", environment: "Grading environment",
    official: "Official", local: "Local environment", digest: "Submission digest",
    execution: "Execution status", review: "Assessment result", executionPath: "Execution path",
    worker: "Product Worker", noWorker: "Product Worker not used",
    assessmentKinds: { task: "Task scoring", component: "Component check", human: "Human review", pending: "Assessment pending" },
    assessmentOutcomes: { passed: "Passed", failed: "Did not pass", pending: "Pending" },
    taskUnscored: "The task has no score yet.",
    grading: { passed: "Passed", failed: "Did not pass", ungraded: "Not scored" },
    statuses: { queued: "Queued", running: "Running", completed: "Completed", failed: "Execution failed", timed_out: "Timed out", cancelled: "Cancelled" },
    labels: { appworld: "AppWorld", sheet: "SpreadsheetBench" },
  },
};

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

function storageKey(account: string, suite: string) {
  return `dara-formal-pending:${encodeURIComponent(account)}:${encodeURIComponent(suite)}`;
}

function storedRequest(account: string, suite: string) {
  try {
    const saved = sessionStorage.getItem(storageKey(account, suite));
    if (saved && /^[a-f0-9-]{36}$/i.test(saved)) return saved;
  } catch { /* Memory retains the key for clients with unavailable session storage. */ }
}

function saveRequest(account: string, suite: string, idempotency?: string) {
  try {
    if (idempotency) sessionStorage.setItem(storageKey(account, suite), idempotency);
    else sessionStorage.removeItem(storageKey(account, suite));
  } catch { /* Memory retains the key for clients with unavailable session storage. */ }
}

export default function ResearchFormalEvaluationPage({ account, client }: { account: string; client?: HarnessClient }) {
  const { locale } = useI18n();
  const t = copy[locale];
  const [catalog, setCatalog] = useState<Catalog>();
  const [catalogError, setCatalogError] = useState("");
  const [group, setGroup] = useState<Group | "all">("all");
  const [chosen, setChosen] = useState<string>();
  const [confirming, setConfirming] = useState<string>();
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState("");
  const action = useRef<AbortController | null>(null);
  const pending = useRef(new Map<string, string>());
  const { runs, selected, reload, historyError, detailError, detailsLoaded, record, open, refresh } =
    useResearchEvaluationRuns<Run>(client, runsPath, t.unavailable);

  useEffect(() => () => action.current?.abort(), [client]);

  useEffect(() => {
    if (!client) return;
    const controller = new AbortController();
    const { signal } = controller;
    void client.get<Catalog>(formalEvaluationPath + "/catalog", signal).then(value => {
      if (signal.aborted) return;
      if (value.mode !== "formal") throw new Error(t.unavailable);
      setCatalog(value);
      setCatalogError("");
    }).catch(error => {
      if (!signal.aborted) setCatalogError(error instanceof HarnessError && error.status === 403 ? t.unauthorized : t.unavailable);
    });
    return () => controller.abort();
  }, [client, reload, t.unavailable, t.unauthorized]);

  const cards = catalog && catalogBenchmarks(catalog);
  const visibleCards = cards?.filter(card => group === "all" || card.group === group);
  const modelInfo = [catalog?.model || t.configuredModel, catalog?.reasoning_effort].filter(Boolean).join(" · ");
  const ready = Boolean(client && catalog?.enabled && !catalogError);
  const picked = visibleCards?.find(card => card.id === chosen && card.available);
  const confirmation = cards?.find(card => card.id === confirming && card.available);
  const label = (suite: string) => cards?.find(card => card.id === suite)?.label
    ?? (suite === "appworld" || suite === "sheet" ? t.labels[suite] : suite);
  const status = (run: Run) => active(run) && run.cancel_requested ? t.cancelling : t.statuses[run.status];

  async function submit(suite: string) {
    // The only paid POST starts from the confirmation for this specific task.
    if (!client || !ready || action.current || confirmation?.id !== suite) return;
    const controller = new AbortController();
    action.current = controller;
    const idempotency = pending.current.get(suite) ?? storedRequest(account, suite) ?? key();
    pending.current.set(suite, idempotency);
    saveRequest(account, suite, idempotency);
    setConfirming(undefined);
    setBusy("submit");
    setActionError("");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const run = await client.write<Run>(runsPath, "POST", { suite, confirm_paid: true }, idempotency, signal);
      if (controller.signal.aborted) return;
      pending.current.delete(suite);
      saveRequest(account, suite);
      setChosen(undefined);
      record(run, true);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof HarnessError && error.status === 409) {
        pending.current.delete(suite);
        saveRequest(account, suite);
      }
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
  const assessment = terminal ? receipt?.assessment : undefined;
  const legacyGrade = terminal && !assessment ? receipt?.grading : undefined;
  const ungraded = terminal && !assessment && !reading && (!legacyGrade || legacyGrade === "ungraded");
  const completedUngraded = selected?.status === "completed" && receipt?.grading === "ungraded";
  const taskScored = assessment ? assessment.kind === "task" && assessment.outcome !== "pending"
    : legacyGrade === "passed" || legacyGrade === "failed";
  const confirmRun = confirmation?.max_model_calls === 0 ? t.confirmNoModel : t.confirm;

  return <section className="dara-evaluation dara-formal-evaluation" aria-labelledby="dara-formal-heading">
    <header className="dara-evaluation-intro">
      <h1 id="dara-formal-heading">{t.title}</h1>
      <ResearchEvaluationModes />
      <p>{t.intro}</p>
    </header>
    <div className="dara-evaluation-grid dara-formal-grid">
      <section className="dara-evaluation-panel" aria-labelledby="dara-formal-tasks">
        <h2 id="dara-formal-tasks">{t.tasks}</h2>
        {ready && <p className="dara-evaluation-risk"><TriangleAlert size={16} aria-hidden="true" />{t.paidNote}</p>}
        {!client && <p role="status">{t.notConnected}</p>}
        {client && catalogError && <p role="alert">{catalogError}{" "}
          <button type="button" className="dara-evaluation-link" onClick={refresh}>{t.retry}</button>
        </p>}
        {client && !catalog && !catalogError && <p role="status">{t.loading}</p>}
        {catalog && !catalog.enabled && !catalogError && <p role="status">{catalog.reason ?? t.disabled}</p>}
        {catalog?.benchmarks && cards && visibleCards && <div className="dara-formal-filter">
          <label>{t.group}<select value={group} onChange={event => {
            setGroup(event.target.value as Group | "all");
            setChosen(undefined);
          }}>
            <option value="all">{t.all}</option>
            {groups.map(value => <option value={value} key={value}>{t.groups[value]}</option>)}
          </select></label>
          <small role="status">{t.matching(visibleCards.length, cards.length)}</small>
        </div>}
        {visibleCards?.length === 0 && <p>{t.noBenchmarks}</p>}
        {!!visibleCards?.length && <div key={group} className="dara-evaluation-cards dara-formal-cards" role="radiogroup" aria-label={t.tasks}>
          {visibleCards.map(card => {
            const canRun = ready && card.available;
            return <label className="dara-evaluation-card dara-formal-card" key={card.id}>
              <input type="radio" name="dara-formal-suite" checked={chosen === card.id} onChange={() => setChosen(card.id)}
                disabled={!canRun || Boolean(busy)} />
              <span className="dara-formal-card-body">
                <span className="dara-formal-card-head"><strong>{card.label}</strong>
                  <span className="dara-formal-availability" data-ready={canRun}>{canRun ? t.ready : t.blocked}</span>
                </span>
                <small>{t.task} <bdi>{card.task}</bdi> · {t.modes[card.mode]}</small>
                {card.description && <small>{card.description}</small>}
                <small className="dara-formal-card-meta">
                  <span>{t.inputs[card.inputs]}</span><span>{t.callsLimit(card.max_model_calls)}</span>
                </small>
                {!card.available && <small className="dara-formal-reason">{card.reason || t.cardDisabled}</small>}
              </span>
            </label>;
          })}
        </div>}
        <div className="dara-formal-start">
          <button type="button" className="dara-evaluation-button dara-evaluation-primary" disabled={!ready || !picked || Boolean(busy)}
            onClick={() => { if (ready && picked && !busy) setConfirming(picked.id); }}>
            <Play size={14} aria-hidden="true" />{busy === "submit" ? t.submitting : t.start}
          </button>
          {picked && <small>{picked.label} · {t.callsLimit(picked.max_model_calls)}</small>}
        </div>
        {actionError && <p className="dara-evaluation-error" role="alert">{actionError}</p>}
      </section>
      <div className="dara-evaluation-runs">
        <section className="dara-evaluation-panel" aria-labelledby="dara-formal-history">
          <div className="dara-evaluation-header">
            <h2 id="dara-formal-history">{t.history}</h2>
            {client && <button type="button" className="dara-evaluation-button" onClick={refresh} aria-label={t.refresh} title={t.refresh}>
              <RefreshCw size={15} aria-hidden="true" />
            </button>}
          </div>
          {historyError && <p role="alert">{historyError}</p>}
          {client && !runs && !historyError && <p role="status">{t.historyLoading}</p>}
          {runs?.length === 0 && <p>{t.empty}</p>}
          {client && !!runs?.length && <ul className="dara-evaluation-history">
            {runs.map(run => <li key={run.id}>
              <button type="button" aria-pressed={selected?.id === run.id} onClick={() => open(run.id)}>
                <Clock3 size={15} aria-hidden="true" />
                <span><strong>{label(run.suite)}</strong>
                  <small><time dateTime={run.created_at}>{formatTime(run.created_at)}</time> · {status(run)}</small>
                </span>
                <ChevronRight size={16} aria-hidden="true" />
              </button>
            </li>)}
          </ul>}
        </section>
        {selected && <section className="dara-evaluation-panel" aria-labelledby="dara-formal-receipt">
          <div className="dara-evaluation-header">
            <h2 id="dara-formal-receipt">{t.receipt}</h2>
            <span className="dara-formal-execution" aria-live="polite">{t.execution}<strong>{status(selected)}</strong></span>
          </div>
          <p>{label(selected.suite)}{receipt && <> · {receipt.task}</>}</p>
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
            {receipt.mode && <div><dt>{t.purpose}</dt><dd>{t.modes[receipt.mode]}</dd></div>}
            {typeof receipt.product_worker === "boolean" && <div><dt>{t.executionPath}</dt>
              <dd>{receipt.product_worker ? t.worker : t.noWorker}</dd>
            </div>}
            {taskScored && receipt.judge && <div><dt>{t.by}</dt><dd>{receipt.judge}</dd></div>}
            {taskScored && (receipt.official_environment != null || receipt.recalc_method) && <div><dt>{t.environment}</dt>
              <dd>{receipt.official_environment == null ? "" : receipt.official_environment ? t.official : t.local}
                {receipt.official_environment != null && receipt.recalc_method && " · "}{receipt.recalc_method}</dd></div>}
            {receipt.model_calls != null && <div><dt>{t.calls}</dt><dd>{receipt.model_calls} · {[receipt.model, receipt.reasoning_effort].filter(Boolean).join(" · ")}</dd></div>}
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
        <p><strong>{confirmation.label}</strong> · {confirmation.task} · {t.modes[confirmation.mode]}</p>
        <p>{confirmation.max_model_calls === 0 ? t.noModel : t.risk(modelInfo, confirmation.max_model_calls)}</p>
        <footer>
          <button type="button" className="dara-secondary" autoFocus onClick={() => setConfirming(undefined)}>{t.back}</button>
          <button type="button" className="dara-primary" onClick={() => void submit(confirmation.id)}>{confirmRun}</button>
        </footer>
      </div>
    </Dialog>}
  </section>;
}
