import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { ChevronRight, ClipboardList, Plus, RefreshCw } from "lucide-react";
import { Link } from "react-router-dom";
import { useI18n } from "@/i18n";
import type { LeaderboardRaw } from "@/lib/api";
import { Dialog } from "../workspace/components";
import { desktopBridge } from "../workspace/desktopSession";
import { HarnessError, type HarnessClient } from "../workspace/harnessClient";
import ResearchWorkbenchSetup from "./ResearchWorkbenchSetup";
import { countText, displayName, memoryMetricBreakdown, pair, readPendingPlan, score, scoreNotes, workbenchCopy, workbenchPath, writePendingPlan,
  type Board, type Plan, type Row, type WorkbenchCopy } from "./researchWorkbench";
import "./research-workbench.css";

function dateText(value: string, locale: string, compact = false) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : new Intl.DateTimeFormat(locale === "zh" ? "zh-CN" : "en-US",
    { dateStyle: compact ? "short" : "medium", timeStyle: "short" }).format(date);
}

function running(row?: Row | null) {
  return row?.status === "running" || row?.status === "cancelling";
}

function ScoreValue({ row, copy: t, basis, inTable }: {
  row: Row; copy: WorkbenchCopy; basis?: string; inTable?: boolean;
}) {
  const value = score(row);
  const notes = scoreNotes(row, t, value !== null);
  const singleCase = inTable && row.graded === 1;
  const ratio = pair(row.passed, row.graded);
  return <div className="dara-workbench-score-value">
    {value !== null && <>
      {!singleCase && <strong className="dara-workbench-score">{value}</strong>}
      <span className="sr-only">{t.scored}</span>
      {singleCase
        ? <strong className="dara-workbench-score">{ratio}</strong>
        : <small className="dara-workbench-score-ratio" title={t.scored}>{ratio}</small>}
      {basis && <small>{basis}</small>}
    </>}
    {notes.length > 0 && <small className="dara-workbench-score-notes">
      {notes.map(note => <span key={note}>{note}</span>)}
    </small>}
  </div>;
}

export default function ResearchWorkbenchPage({ client, account }: { client: HarnessClient; account: string }) {
  const { locale } = useI18n();
  const t = workbenchCopy[locale];
  const [board, setBoard] = useState<Board>();
  const [readError, setReadError] = useState("");
  const [sequence, setSequence] = useState(0);
  const [filter, setFilter] = useState("");
  const [view, setView] = useState<{ kind: "setup" } | { kind: "detail"; id: string }>();
  const [fresh, setFresh] = useState<Row>();
  const [busy, setBusy] = useState(false);
  const [cancelling, setCancelling] = useState<string>();
  const [problem, setProblem] = useState("");
  const [revoked, setRevoked] = useState(false);
  const focus = useRef<HTMLElement | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const mutation = useRef<AbortController | null>(null);
  const [pendingPlan, setPendingPlan] = useState<Plan | null>();
  const nativePicker = desktopBridge?.pickEvaluationFolder;
  const canUseDesktop = board?.mode === "desktop" && typeof nativePicker === "function" && !revoked;

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let timer: ReturnType<typeof setTimeout>;
    async function read() {
      let poll = false;
      try {
        const next = await client.get<Board>(workbenchPath, signal);
        if (signal.aborted) return;
        setBoard(next);
        setReadError("");
        setRevoked(false);
        setFresh(previous => previous && ![next.active, ...next.results].some(row => row?.id === previous.id)
          && next.mode === "desktop" ? previous : undefined);
        poll = next.mode === "desktop" && typeof nativePicker === "function" && (running(next.active)
          || (running(fresh) && !next.results.some(row => row.id === fresh?.id)));
      } catch (error) {
        if (signal.aborted) return;
        if (error instanceof HarnessError && [401, 403, 404, 405, 501].includes(error.status)) {
          setBoard(undefined);
          setReadError([404, 405, 501].includes(error.status) ? t.unavailable : t.readDenied);
        } else {
          setReadError(t.readError);
          poll = typeof nativePicker === "function";
        }
      }
      if (poll && !signal.aborted) timer = setTimeout(() => void read(), 1200);
    }
    void read();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [client, sequence, nativePicker, fresh, t]);
  useEffect(() => () => mutation.current?.abort(), []);
  useLayoutEffect(() => {
    if (view || !focus.current) return;
    focus.current.focus({ preventScroll: true });
    if (document.activeElement !== focus.current) heading.current?.focus({ preventScroll: true });
    focus.current = null;
  }, [view]);

  const active = canUseDesktop ? board?.active ?? (running(fresh) ? fresh : undefined) : undefined;
  const results = board?.results.filter(row => !running(row)) ?? [];
  const suites = new Map(results.map(row => [row.suite, displayName(row.label)]));
  const visible = results.filter(row => !filter || row.suite === filter);
  const selection = view?.kind === "detail" ? view.id : undefined;
  const detail = active?.id === selection ? active : visible.find(row => row.id === selection)
    ?? (canUseDesktop && fresh?.id === selection ? fresh : undefined);
  const detailMetrics = detail && !running(detail) ? memoryMetricBreakdown(detail) : [];
  const refresh = () => setSequence(count => count + 1);

  function show(next: NonNullable<typeof view>, trigger: HTMLElement) {
    focus.current = trigger;
    setProblem("");
    setView(next);
  }

  function close() {
    setView(undefined);
  }

  function started(row: Row) {
    setFresh(row);
    setCancelling(undefined);
    setView({ kind: "detail", id: row.id });
    refresh();
  }

  function rememberPlan(plan: Plan | null) {
    setPendingPlan(plan);
    writePendingPlan(account, plan);
  }

  function openSetup(trigger: HTMLElement) {
    if (pendingPlan === undefined) setPendingPlan(readPendingPlan(account));
    show({ kind: "setup" }, trigger);
  }

  async function act(action: "cancel" | "reveal", id: string) {
    if (!canUseDesktop || mutation.current || (action === "cancel" && active?.id !== id)) return;
    const controller = new AbortController();
    mutation.current = controller;
    setBusy(true);
    setProblem("");
    try {
      await client.write<Row | { opened: boolean }>(workbenchPath, "POST", { action, id }, undefined, controller.signal);
      if (!controller.signal.aborted && action === "cancel") {
        setCancelling(id);
        refresh();
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof HarnessError && (error.status === 401 || error.status === 403)) {
        setRevoked(true);
        setProblem(t.rejected);
        refresh();
      } else setProblem(t.requestError);
    } finally {
      if (!controller.signal.aborted) {
        mutation.current = null;
        setBusy(false);
      }
    }
  }

  const activeStatus = active?.id && cancelling === active.id && running(active) ? "cancelling" : active?.status;
  return <section className="dara-workbench" aria-labelledby="dara-workbench-title">
    <header className="dara-workbench-heading">
      <h1 id="dara-workbench-title" ref={heading} tabIndex={-1}>
        <span className="dara-workbench-symbol"><ClipboardList size={20} aria-hidden="true" /></span>{t.heading}
      </h1>
      {canUseDesktop && <button type="button" className="dara-primary" disabled={Boolean(active) || !board?.benchmarks?.length}
        onClick={event => openSetup(event.currentTarget)}><Plus size={17} aria-hidden="true" />{t.setup}</button>}
    </header>
    <div className="dara-workbench-toolbar">
      {suites.size > 0 && <label>{t.filter}<select value={filter} onChange={event => setFilter(event.target.value)}>
        <option value="">{t.all}</option>
        {[...suites].map(([id, name]) => <option key={id} value={id}>{name}</option>)}
      </select></label>}
      <div className="dara-workbench-actions">
        <Link to="/research/leaderboard">{t.legacy}</Link>
        <button type="button" className="dara-icon" aria-label={t.refresh} title={t.refresh} onClick={refresh}><RefreshCw size={16} /></button>
      </div>
    </div>
    {active && activeStatus && <div className="dara-workbench-current">
      <div role="status"><strong>{displayName(active.label)}</strong>
        <small>{t.status[activeStatus]} · {pair(active.finished, active.planned)}</small></div>
      <button type="button" className="dara-secondary" onClick={event => show({ kind: "detail", id: active.id }, event.currentTarget)}>
        {t.open}<ChevronRight size={15} aria-hidden="true" />
      </button>
    </div>}
    {readError && <p className="dara-workbench-muted" role="status">{readError}</p>}
    {!board && !readError && <p className="dara-workbench-muted" role="status">{t.loading}</p>}
    {board && !visible.length && !readError && <p className="dara-workbench-empty">{results.length ? t.noMatch : t.empty}</p>}
    {visible.length > 0 && <Scores rows={visible} copy={t} locale={locale} open={(id, button) => show({ kind: "detail", id }, button)} />}
    {view?.kind === "setup" && canUseDesktop && board && nativePicker && <ResearchWorkbenchSetup client={client} board={board}
      pick={kind => nativePicker.call(desktopBridge, kind)} copy={t} close={close} started={started} refresh={refresh}
      pending={pendingPlan ?? undefined} rememberPlan={rememberPlan} />}
    {detail && <Dialog title={running(detail) ? t.progress : t.detail} className="dara-workbench-dialog" closeLabel={t.close} close={close}>
      <div className="dara-workbench-result">
        <div className="dara-workbench-result-title">
          <div><h3>{displayName(detail.label)}</h3><span>{displayName(detail.split)} · {t.kind[detail.kind]}</span></div>
          {!running(detail) && <ScoreValue row={detail} copy={t}
            basis={detailMetrics.length === 2 ? t.perQuestionPassRate : undefined} />}
        </div>
        <dl className="dara-workbench-data">
          {detailMetrics.map(({ metric, passed, graded }) => <div className="dara-workbench-metric" key={metric}>
            <dt>{t.memoryMetrics[metric]}</dt>
            <dd title={t.scored}><span className="sr-only">{t.scored} </span><span>{pair(passed, graded)}</span></dd>
          </div>)}
          <div><dt>{t.state}</dt><dd role={running(detail) ? "status" : undefined}>
            {t.status[active?.id === detail.id && activeStatus ? activeStatus : detail.status]}</dd></div>
          {detail.model && <div><dt>{t.model}</dt><dd>{displayName(detail.model)} {detail.effort ?? ""}</dd></div>}
          <div><dt>{detail.status === "completed" ? t.finished : t.processed}</dt><dd>{pair(detail.finished, detail.planned)}</dd></div>
          <div><dt>{t.scope}</dt><dd>{pair(detail.planned, detail.total)}</dd></div>
          {!running(detail) && <>
            <div><dt>{t.time}</dt><dd><time dateTime={detail.created_at}>{dateText(detail.created_at, locale)}</time></dd></div>
            <div><dt>{t.origin}</dt><dd>{t.source[detail.source]}</dd></div>
            {canUseDesktop && <>
              <div><dt>{t.delivered}</dt><dd>{countText(detail.submitted)}</dd></div>
              <div><dt>{t.errors}</dt><dd>{countText(detail.errors)}</dd></div>
              <div><dt>{t.calls}</dt><dd>{detail.calls == null ? t.unknown : pair(detail.calls, detail.max_calls)}</dd></div>
              {detail.revision && <div><dt>{t.version}</dt><dd>{displayName(detail.revision)}</dd></div>}
            </>}
          </>}
        </dl>
        {problem && <p role="alert" className="dara-workbench-error">{problem}</p>}
        <footer className="dara-workbench-actions">
          {canUseDesktop && active?.id === detail.id && activeStatus === "running" &&
            <button type="button" className="dara-secondary" disabled={busy} onClick={() => void act("cancel", detail.id)}>{t.cancel}</button>}
          {canUseDesktop && detail.can_reveal === true &&
            <button type="button" className="dara-secondary" disabled={busy} onClick={() => void act("reveal", detail.id)}>{t.reveal}</button>}
        </footer>
      </div>
    </Dialog>}
  </section>;
}

function Scores({ rows, copy: t, locale, open }: {
  rows: Row[]; copy: WorkbenchCopy; locale: string; open: (id: string, button: HTMLButtonElement) => void;
}) {
  return <table className="dara-workbench-table dara-workbench-scores" aria-label={t.heading}>
    <colgroup><col className="dara-workbench-benchmark-col" /><col className="dara-workbench-score-col" />
      <col className="dara-workbench-cases-col" /><col className="dara-workbench-time-col" /><col /></colgroup>
    <thead><tr><th scope="col">{t.benchmark}</th>
      <th scope="col">{t.score}<small>{t.scored}</small></th><th scope="col">{t.coverage}</th>
      <th scope="col">{t.time}</th><th scope="col">{t.type}</th></tr></thead>
    <tbody>{rows.map(row => <tr key={row.id}>
      <th scope="row"><button className="dara-workbench-row-link" type="button" onClick={event => open(row.id, event.currentTarget)}>
        <span><strong>{displayName(row.label)}</strong>
          <span className="dara-workbench-row-meta">
            <small title={displayName(row.split)}>{displayName(row.split)}</small>
            {row.source === "imported" && <small className="dara-workbench-imported">{t.source.imported}</small>}
          </span>
        </span>
        <ChevronRight size={15} aria-hidden="true" />
      </button></th>
      <td><ScoreValue row={row} copy={t} inTable /></td>
      <td className="dara-workbench-counts"><span className="dara-workbench-mobile-label">{t.coverage}</span>{pair(row.planned, row.total)}</td>
      <td><time dateTime={row.created_at} title={dateText(row.created_at, locale)}>{dateText(row.created_at, locale, true)}</time></td>
      <td>{row.kind !== "pending" && <span className="dara-workbench-kind" data-kind={row.kind}>
        {row.kind === "human" ? t.humanReview : t.kind[row.kind]}</span>}
        {row.status !== "completed" && <small data-status={row.status}>{t.status[row.status]}</small>}</td>
    </tr>)}</tbody>
  </table>;
}

export function ResearchLegacyScores({ client }: { client: HarnessClient }) {
  const { locale } = useI18n();
  const t = workbenchCopy[locale];
  const [raw, setRaw] = useState<LeaderboardRaw>();
  const [failed, setFailed] = useState(false);
  const [sequence, setSequence] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void client.get<{ raw: LeaderboardRaw }>("/research/leaderboard", controller.signal).then(value => {
      if (!controller.signal.aborted) { setRaw(value.raw); setFailed(false); }
    }).catch(() => { if (!controller.signal.aborted) { setRaw(undefined); setFailed(true); } });
    return () => controller.abort();
  }, [client, sequence]);
  const scores = raw?.entries.filter(entry => entry.source?.trim() && !/seed|demo|simulat|synthetic|fixture|mock/i.test(entry.source)
    && Number.isFinite(entry.score)) ?? [];
  return <section className="dara-workbench dara-workbench-legacy" aria-labelledby="dara-workbench-legacy">
    <header className="dara-workbench-heading"><h1 id="dara-workbench-legacy">{t.legacy}</h1>
      <Link to="/research/evaluations">{t.toScores}</Link></header>
    {failed ? <div className="dara-research-offline"><p role="status">{t.readError}</p>
      <button type="button" className="dara-secondary" onClick={() => setSequence(count => count + 1)}>{t.retry}</button></div>
      : !raw ? <p role="status">{t.loading}</p> : scores.length === 0 ? <p className="dara-workbench-empty">{t.empty}</p>
      : <table className="dara-workbench-table" aria-label={t.legacy}>
        <thead><tr><th scope="col">{t.benchmark}</th><th scope="col">{t.score}</th><th scope="col">{t.metric}</th>
          <th scope="col">{t.time}</th><th scope="col">{t.origin}</th></tr></thead>
        <tbody>{scores.map(entry => <tr key={[entry.benchmark, entry.model, entry.harness, entry.split, entry.date].join(":")}>
          <th scope="row"><strong>{displayName(raw.benchmarks?.find(item => item.id === entry.benchmark)?.name ?? entry.benchmark)}</strong>
            <small>{displayName(entry.model)} · {displayName(entry.harness)} · {displayName(entry.split)}</small></th>
          <td className="dara-workbench-score">{entry.score}%</td><td>{displayName(entry.metric)}</td>
          <td><time dateTime={entry.date}>{dateText(entry.date, locale)}</time></td><td>{displayName(entry.source)}</td>
        </tr>)}</tbody>
      </table>}
  </section>;
}
