import { useEffect, useState } from "react";
import type { HarnessClient } from "./harnessClient";
import { pathId } from "./harnessClient";
import { schedules } from "./harnessProactive";
type Candidate = { query_index: number; monitorable: boolean; numeric_columns: string[] };
type Baseline = { id: string; version: number; summary: string };
type Suggestion = { id: string; text: string; watch_candidates: Candidate[]; evidence: { task_id: string; question: string }[];
  this_week_expires_at?: string | null };
type Selection = { query_index: number; column: string; min_relative_change: number };

function localExpiry(value: string) {
  return new Intl.DateTimeFormat("zh-CN", { dateStyle: "full", timeStyle: "medium" }).format(new Date(value));
}

function WatchForm({ candidates, expiry, acceptsSuggestion, save }: {
  candidates: Candidate[];
  expiry?: string | null;
  acceptsSuggestion?: boolean;
  save: (watch: Selection, schedule: string | null, temporary: boolean) => Promise<void>;
}) {
  const choices = candidates.filter(c => c.monitorable).flatMap(c => c.numeric_columns.map(column => ({ query_index: c.query_index, column })));
  const [index, setIndex] = useState("");
  const [threshold, setThreshold] = useState("5");
  const [schedule, setSchedule] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  if (!choices.length) return <p>这份分析没有可监测的单行数值指标。</p>;
  return <form className="dara-dialog-form dara-watch-setup-form" onSubmit={async event => {
    event.preventDefault();
    if (busy || index === "" || !choices[Number(index)]) return;
    const submitter = (event.nativeEvent as SubmitEvent).submitter as HTMLButtonElement | null;
    const temporary = submitter?.value === "this-week";
    if (temporary && !expiry) return;
    setBusy(true); setError("");
    try { await save({ ...choices[Number(index)], min_relative_change: Number(threshold) / 100 }, schedule || null, temporary); }
    catch (problem) { setError(String(problem)); } finally { setBusy(false); }
  }}>
    <label>关注指标<select required value={index} onChange={e => setIndex(e.target.value)}>
      <option value="">选择指标</option>{choices.map((c, i) => <option key={i} value={i}>查询 {c.query_index + 1} · {c.column}</option>)}</select></label>
    <label>变化阈值（%）<input type="number" required min="0.01" step="any" value={threshold} onChange={e => setThreshold(e.target.value)} /></label>
    <label>检查方式<select value={schedule} onChange={e => setSchedule(e.target.value)}>
      {Object.entries(schedules).map(([v, name]) => <option key={v} value={v}>{name}</option>)}</select></label>
    {acceptsSuggestion && expiry && <p className="dara-settings-description">
      仅本周接受的截止时间为 <time dateTime={expiry}>{localExpiry(expiry)}</time>（浏览器当前时区）。
    </p>}
    <div className="dara-settings-form-actions">
      <button type="submit" className="dara-secondary" disabled={busy || !index}>{acceptsSuggestion ? "长期接受" : "确认关注"}</button>
      {acceptsSuggestion && <button type="submit" value="this-week" className="dara-secondary"
        disabled={busy || !index || !expiry}>仅本周接受</button>}
    </div>
    {error && <p role="alert">{error}</p>}
  </form>;
}

export function HarnessWatchSetup({ client, refresh }: { client: HarnessClient; refresh: () => Promise<void> }) {
  const [baselines, setBaselines] = useState<Baseline[]>();
  const [baselinesUnavailable, setBaselinesUnavailable] = useState(false);
  const [baseline, setBaseline] = useState("");
  const [note, setNote] = useState("");
  const [options, setOptions] = useState<{ref: string; sources: string[]; candidates: Candidate[]}>();
  useEffect(() => {
    const c = new AbortController();
    void client.get<{ items: Baseline[] }>("/memories?kind=analysis", c.signal).then(({ items }) => {
      if (!c.signal.aborted) setBaselines(items);
    }).catch(error => {
      if (c.signal.aborted) return;
      setBaselinesUnavailable(true);
      setNote(String(error));
    });
    return () => c.abort();
  }, [client]);
  useEffect(() => {
    const b = baselines?.find(row => row.id === baseline);
    if (!b) return;
    const c = new AbortController();
    const ref = "memory:" + b.id + "@" + b.version;
    void Promise.all([client.get<{text: string}>("/memories/" + pathId(b.id), c.signal),
      client.get<Candidate[]>("/subscriptions/watch-candidates?baseline_ref=" + pathId(ref), c.signal)]).then(([body, candidates]) => {
        if (c.signal.aborted) return;
        const sources: {path: string}[] = JSON.parse(body.text).sources;
        setOptions({ ref, sources: sources.map(s => s.path), candidates });
      }).catch(e => { if (!c.signal.aborted) setNote(String(e)); });
    return () => c.abort();
  }, [baseline, baselines, client]);
  return <>
    <label className="dara-watch-baseline">已核验的分析<select value={baseline} disabled={!baselines?.length}
      onChange={e => { setOptions(undefined); setBaseline(e.target.value); }}>
      <option value="">{baselinesUnavailable ? "暂时无法读取分析" : !baselines ? "正在读取分析…" : baselines.length ? "选择分析" : "暂无可用分析"}</option>
      {baselines?.map(b => <option key={b.id} value={b.id}>{b.summary}</option>)}</select></label>
    {options && <WatchForm key={options.ref} candidates={options.candidates} save={async (watch, schedule) => {
      await client.write("/subscriptions", "POST", { goal: "持续关注 " + watch.column, subject_ref: options.sources[0],
        resources: options.sources, event_filter: {kind: "source_changed"}, capability_ref: "analysis_watch@1", baseline_ref: options.ref, watch, schedule });
      setBaseline(""); setOptions(undefined); setNote("已添加关注。"); await refresh();
    }} />}
    {note && <p role="status">{note}</p>}
  </>;
}

export function HarnessWatchSuggestions({ client, refresh }: { client: HarnessClient; refresh?: () => Promise<void> }) {
  const [suggestions, setSuggestions] = useState<Suggestion[]>();
  const [note, setNote] = useState("");
  useEffect(() => {
    const c = new AbortController();
    void client.get<Suggestion[]>("/suggestions?status=pending", c.signal).then(items => {
      if (!c.signal.aborted) setSuggestions(items);
    }).catch(error => { if (!c.signal.aborted) setNote(String(error)); });
    return () => c.abort();
  }, [client]);
  return <>
    {!suggestions && !note && <p role="status">正在读取建议…</p>}
    {suggestions?.length === 0 && <p>暂无新的关注建议。</p>}
    {suggestions?.map(s => <details className="dara-watch-suggestion" key={s.id}><summary>关注建议 · {s.text}</summary>
      <ul>{s.evidence.map(e => <li key={e.task_id}>{e.question}</li>)}</ul>
      <WatchForm candidates={s.watch_candidates} expiry={s.this_week_expires_at} acceptsSuggestion
        save={async (watch, schedule, onlyThisWeek) => {
          const { subscription } = await client.write<{ subscription: { expires_at?: string | null } }>(
            "/suggestions/" + pathId(s.id) + "/accept", "POST", { watch, schedule, only_this_week: onlyThisWeek });
          setSuggestions(values => values?.filter(v => v.id !== s.id));
          setNote(subscription.expires_at
            ? "已接受关注建议，截止时间为 " + localExpiry(subscription.expires_at) + "（浏览器当前时区）。"
            : "已长期接受关注建议。");
          await refresh?.();
        }} />
      <button type="button" className="dara-secondary" onClick={async () => {
        try { await client.write("/suggestions/" + pathId(s.id) + "/dismiss", "POST"); setSuggestions(values => values?.filter(v => v.id !== s.id)); }
        catch (error) { setNote(String(error)); }
      }}>忽略建议</button></details>)}
    {note && <p role="status">{note}</p>}
  </>;
}
