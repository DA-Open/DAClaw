import { useEffect, useRef, useState } from "react";
import { ChevronRight, Clock3, Play, RefreshCw } from "lucide-react";
import { useI18n } from "@/i18n";
import { HarnessError, key, type HarnessClient } from "../workspace/harnessClient";
import { ResearchEvaluationModes } from "./ResearchEvaluationModes";
import {
  evaluationActive as active, evaluationError as explanation, evaluationRunPath,
  type EvaluationRun, useResearchEvaluationRuns,
} from "./useResearchEvaluationRuns";

const base = "/research/evaluations";
const runsPath = base + "/runs";
const maxCases = 2;

type Card = { id: string; label: string; description: string; available: boolean; reason: string | null };
type Catalog = {
  enabled: boolean;
  reason: string | null;
  cards: Card[];
  mode: "offline_validation";
};
type CaseResult = {
  id: string;
  status: "delivered" | "failed" | "unsupported";
  verified: boolean;
  elapsed_ms: number;
  model_calls: number;
  tool_actions: number;
  sha256: string | null;
  trace: string[];
  detail: string;
};
type Run = EvaluationRun & {
  cases: string[];
  result: { denominator: number; official_judge: false; model: "scripted"; cases: CaseResult[] } | null;
};

const copy = {
  zh: {
    title: "评测执行", offline: "离线验证", intro: "选择 1–2 张任务卡，用脚本验证执行流程。",
    boundary: "离线验证不会产生模型费用，结果不计入排行榜。",
    login: "请连接 Harness 服务后运行评测。",
    loading: "正在加载评测卡…", unavailable: "评测执行服务暂不可用。", disabled: "当前环境未启用评测执行。",
    cards: "任务卡", unavailableCard: "当前环境不可用", start: "开始离线验证",
    submit: "正在提交…", cancel: "取消运行", retry: "重试", refresh: "刷新运行历史",
    history: "运行历史", historyLoading: "正在加载运行历史…", empty: "暂无账号运行记录。",
    receipt: "运行回执", awaiting: "正在等待执行回执。", receiptLoading: "正在读取运行回执…", model: "脚本模型", trace: "执行摘要",
    result: (count: number) => `本次验证 ${count} 张任务卡`,
    metrics: (item: CaseResult) => `${item.elapsed_ms} ms · ${item.model_calls} 次模型调用 · ${item.tool_actions} 次工具操作`,
    statuses: {
      queued: "已排队", running: "执行中", completed: "已完成", failed: "执行失败", timed_out: "已超时", cancelled: "已取消",
    },
    cancelling: "取消中",
    caseStatus: { delivered: "已交付", failed: "失败", unsupported: "不支持" },
    verified: "已验证",
    unverified: "待验证",
  },
  en: {
    title: "Evaluation Runs", offline: "Offline validation", intro: "Choose 1–2 task cards to validate the execution flow with a scripted runner.",
    boundary: "Offline validation uses no paid models and does not count toward the leaderboard.",
    login: "Connect to a Harness service to run evaluations.",
    loading: "Loading evaluation cards…", unavailable: "The evaluation service is temporarily unavailable.", disabled: "Evaluation runs are disabled in this environment.",
    cards: "Task cards", unavailableCard: "Unavailable in this environment", start: "Start offline validation",
    submit: "Submitting…", cancel: "Cancel run", retry: "Retry", refresh: "Refresh run history",
    history: "Run history", historyLoading: "Loading run history…", empty: "There are no runs for this account.",
    receipt: "Run receipt", awaiting: "Waiting for the execution receipt.", receiptLoading: "Loading the run receipt…", model: "Scripted model", trace: "Execution summary",
    result: (count: number) => `Task cards in this run: ${count}`,
    metrics: (item: CaseResult) => `${item.elapsed_ms} ms · ${item.model_calls} model calls · ${item.tool_actions} tool actions`,
    statuses: {
      queued: "Queued", running: "Running", completed: "Completed", failed: "Failed", timed_out: "Timed out", cancelled: "Cancelled",
    },
    cancelling: "Cancelling",
    caseStatus: { delivered: "Delivered", failed: "Failed", unsupported: "Unsupported" },
    verified: "Verified",
    unverified: "Unverified",
  },
};

export default function ResearchEvaluationPage({ client }: { client?: HarnessClient }) {
  const { locale } = useI18n();
  const t = copy[locale];
  const [catalog, setCatalog] = useState<Catalog>();
  const [chosen, setChosen] = useState<string[]>([]);
  const [catalogError, setCatalogError] = useState(false);
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState("");
  const action = useRef<AbortController | null>(null);
  const pending = useRef<{ selection: string; key: string } | null>(null);
  const { runs, selected, reload, historyError, detailError, record, open, refresh } =
    useResearchEvaluationRuns<Run>(client, runsPath, t.unavailable);

  useEffect(() => () => action.current?.abort(), [client]);

  useEffect(() => {
    if (!client) return;
    const controller = new AbortController();
    const { signal } = controller;
    void client.get<Catalog>(base + "/catalog", signal).then(value => {
      if (!signal.aborted) {
        setCatalog(value);
        setChosen(current => current.filter(id => value.cards.some(card => card.id === id && card.available)));
        setCatalogError(false);
      }
    }).catch(() => { if (!signal.aborted) setCatalogError(true); });
    return () => controller.abort();
  }, [client, reload]);

  function changeChoice(id: string) {
    setChosen(previous => previous.includes(id) ? previous.filter(item => item !== id) : [...previous, id]);
  }

  async function submit(service: HarnessClient, cases: string[]) {
    if (action.current) return;
    const controller = new AbortController();
    action.current = controller;
    const selection = JSON.stringify([...cases].sort());
    const idempotency = pending.current?.selection === selection ? pending.current.key : key();
    pending.current = { selection, key: idempotency };
    setBusy("submit");
    setActionError("");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const run = await service.write<Run>(runsPath, "POST", { cases }, idempotency, signal);
      if (controller.signal.aborted) return;
      pending.current = null;
      record(run, true);
    } catch (error) {
      if (!controller.signal.aborted) {
        if (error instanceof HarnessError && error.status === 409) pending.current = null;
        setActionError(explanation(error, t.unavailable));
      }
    } finally {
      if (action.current === controller) {
        action.current = null;
        if (!controller.signal.aborted) setBusy("");
      }
    }
  }

  async function cancel(service: HarnessClient, id: string) {
    if (action.current) return;
    const controller = new AbortController();
    action.current = controller;
    setBusy(id);
    setActionError("");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const run = await service.write<Run>(evaluationRunPath(runsPath, id) + "/cancel", "POST", undefined, undefined, signal);
      if (!controller.signal.aborted) record(run);
    } catch (error) {
      if (!controller.signal.aborted) setActionError(explanation(error, t.unavailable));
    } finally {
      if (action.current === controller) {
        action.current = null;
        if (!controller.signal.aborted) setBusy("");
      }
    }
  }

  const picked = catalog?.cards.filter(card => card.available && chosen.includes(card.id)).map(card => card.id) ?? [];
  const label = (id: string) => catalog?.cards.find(card => card.id === id)?.label ?? id;
  const status = (run: Run) => active(run) && run.cancel_requested ? t.cancelling : t.statuses[run.status];
  const formatTime = (iso: string) => new Date(iso).toLocaleString(locale === "zh" ? "zh-CN" : "en-US", {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  return <section className="dara-evaluation" aria-labelledby="dara-eval-heading">
    <header className="dara-evaluation-intro">
      <h1 id="dara-eval-heading">{t.title}</h1>
      <ResearchEvaluationModes />
      <p>{t.intro}</p>
      <p>{t.boundary}</p>
    </header>
    <div className="dara-evaluation-grid">
      <form className="dara-evaluation-panel" onSubmit={event => {
        event.preventDefault();
        if (client && catalog?.enabled && !catalogError && picked.length > 0 && picked.length <= maxCases) {
          void submit(client, picked);
        }
      }}>
        <h2>{t.cards}</h2>
        {!client && <p role="status">{t.login}</p>}
        {client && catalogError && <p role="alert">{t.unavailable}{" "}
          <button type="button" className="dara-evaluation-link" onClick={refresh}>{t.retry}</button>
        </p>}
        {client && !catalog && !catalogError && <p role="status">{t.loading}</p>}
        {catalog && !catalog.enabled && <p role="status">{catalog.reason ?? t.disabled}</p>}
        {catalog && <div className="dara-evaluation-cards" role="group" aria-label={t.cards}>
          {catalog.cards.map(card => <label className="dara-evaluation-card" key={card.id}>
            <input type="checkbox" checked={picked.includes(card.id)} onChange={() => changeChoice(card.id)}
              disabled={!catalog.enabled || catalogError || !card.available || Boolean(busy) || (picked.length >= maxCases && !picked.includes(card.id))} />
            <span><strong>{card.label}</strong>
              <small>{card.description}</small>
              {!card.available && <small>{card.reason ?? t.unavailableCard}</small>}
            </span>
          </label>)}
        </div>}
        <button className="dara-evaluation-button dara-evaluation-primary" type="submit"
          disabled={!client || !catalog?.enabled || catalogError || !picked.length || picked.length > maxCases || Boolean(busy)}>
          <Play size={14} aria-hidden="true" />{busy === "submit" ? t.submit : t.start}
        </button>
      </form>

      <div className="dara-evaluation-runs">
        <section className="dara-evaluation-panel" aria-labelledby="dara-eval-history">
          <div className="dara-evaluation-header">
            <h2 id="dara-eval-history">{t.history}</h2>
            {client && <button type="button" className="dara-evaluation-button" onClick={refresh} aria-label={t.refresh} title={t.refresh}>
              <RefreshCw size={15} aria-hidden="true" />
            </button>}
          </div>
          {historyError && <p role="alert">{historyError}</p>}
          {client && !runs && !historyError && <p role="status">{t.historyLoading}</p>}
          {runs?.length === 0 && <p>{t.empty}</p>}
          {client && !!runs?.length && <ul className="dara-evaluation-history">
            {runs.map(run => <li key={run.id}>
              <button type="button" aria-pressed={selected?.id === run.id} onClick={() => { setActionError(""); open(run.id); }}>
                <Clock3 size={15} aria-hidden="true" />
                <span><strong>{run.cases.map(label).join(" · ")}</strong>
                  <small><time dateTime={run.created_at}>{formatTime(run.created_at)}</time> · {status(run)}</small>
                </span>
                <ChevronRight size={16} aria-hidden="true" />
              </button>
            </li>)}
          </ul>}
        </section>
        {actionError && <p className="dara-evaluation-error" role="alert">{actionError}</p>}
        {selected && <section className="dara-evaluation-panel" aria-labelledby="dara-eval-receipt">
          <div className="dara-evaluation-header">
            <h2 id="dara-eval-receipt">{t.receipt}</h2>
            <span className="dara-evaluation-status" aria-live="polite">{status(selected)}</span>
          </div>
          <p>{selected.cases.map(label).join(" · ")}</p>
          {selected.problem && <p className="dara-evaluation-error">{selected.problem}</p>}
          {detailError?.id === selected.id && <p role="alert" className="dara-evaluation-error">{detailError.message}</p>}
          {active(selected) && <p>{t.awaiting}</p>}
          {selected.status === "completed" && !selected.result && detailError?.id !== selected.id && <p role="status">{t.receiptLoading}</p>}
          {client && active(selected) && !selected.cancel_requested && <button className="dara-evaluation-button" type="button"
            disabled={Boolean(busy)} onClick={() => void cancel(client, selected.id)}>{t.cancel}</button>}
          {selected.result && <>
            <p>{t.offline} · {t.model} · {t.result(selected.result.denominator)}</p>
            <ul className="dara-evaluation-results">
              {selected.result.cases.map(item => <li key={item.id}>
                <div className="dara-evaluation-header">
                  <strong>{label(item.id)}</strong>
                  <span>{t.caseStatus[item.status]} · {item.verified ? t.verified : t.unverified}</span>
                </div>
                <p>{item.detail}</p>
                <p>{t.metrics(item)}</p>
                {(item.trace.length > 0 || item.sha256) && <details>
                  <summary>{t.trace}</summary>
                  {item.trace.length > 0 && <ul>{item.trace.map((entry, index) => <li key={index}>{entry}</li>)}</ul>}
                  {item.sha256 && <p className="dara-evaluation-digest"><code>SHA-256 {item.sha256}</code></p>}
                </details>}
              </li>)}
            </ul>
          </>}
        </section>}
      </div>
    </div>
  </section>;
}
