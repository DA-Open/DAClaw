import { useEffect, useState } from "react";
import type { HarnessClient } from "./harnessClient";
import "./harness-project-overview.css";

type Metrics = { table: number; field: string; min?: number; max?: number; mean?: number };
type Run = { revision: number; at: string; status: string; reason: string; is_current: boolean; verified: boolean;
  tables: { rows: number; columns: number; missing_cells: number }[]; metrics?: Metrics[] };
type Overview = { registered: boolean; can_register: boolean; paused?: boolean; status: string; reason?: string;
  revision?: number; current?: Run; delivery_mode?: "silent" | "digest"; upstream_revisions?: number[] };

const states: Record<string, string> = {
  not_registered: "尚未启用", waiting_for_upload: "请先上传数据表版本", waiting_for_update: "等待检查当前版本",
  paused: "已暂停", queued: "已排队", running: "正在核验", waiting: "等待继续", cancelled: "已取消",
  ready: "已核验", succeeded: "已核验", silent: "已核验 · 仅保存记录",
  failed: "检查失败", skip: "已跳过", defer: "等待下一次检查", recovering: "等待上游完成整理",
};
const reasons: Record<string, string> = {
  upstream_transform_failed: "上游整理失败。旧版本仍可回看。上传修复后的源表后会自动继续。",
  upstream_transform_pending: "正在等待新版本完成整理，当前没有可展示的概览。",
  unchanged_fingerprint: "表内容与上次成功检查相同。",
  version_already_succeeded: "这版已成功核验。",
  source_revision_superseded: "已有更新版本，跳过本次检查。",
  subscription_busy: "上一轮检查尚未完成。",
  daily_budget: "已达到当日检查限额。",
  scope_capacity: "后台任务暂满，稍后继续。",
  verification_failed: "核验失败，未将此结果作为有效概览。",
  resource_permission_revoked: "无法读取此版本，权限已变化。",
  model_error: "处理服务未能完成检查，当前版本没有有效结果。",
};
const stamp = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
const numbers = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 6 });
const shown = (value?: number) => value === undefined ? "—" : numbers.format(value);

function MetricsTable({ metrics }: { metrics: Metrics[] }) {
  if (!metrics.length) return null;
  return <div className="dara-data-grid"><table aria-label="数值字段统计">
    <thead><tr><th>字段</th><th>最小</th><th>最大</th><th>均值</th></tr></thead>
    <tbody>{metrics.map(field => <tr key={JSON.stringify([field.table, field.field])}>
      <th scope="row">{field.table === 1 ? field.field : "表 " + field.table + " · " + field.field}</th>
      <td>{shown(field.min)}</td><td>{shown(field.max)}</td><td>{shown(field.mean)}</td>
    </tr>)}</tbody>
  </table></div>;
}

export function HarnessProjectOverview({ client, endpoint, onClose }: {
  client: HarnessClient; endpoint: string; onClose: () => void;
}) {
  const [view, setView] = useState<Overview>();
  const [runs, setRuns] = useState<Run[]>([]);
  const [olderId, setOlderId] = useState<number>();
  const [newerId, setNewerId] = useState<number>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [runError, setRunError] = useState("");
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    async function read() {
      try {
        const response = await client.get<Overview>(endpoint, controller.signal);
        if (controller.signal.aborted) return;
        setView(response); setError("");
        if (response.registered) {
          const history = await client.get<{ items: Run[] }>(endpoint + "/runs", controller.signal);
          if (!controller.signal.aborted) setRuns(history.items);
        } else setRuns([]);
      } catch (e) {
        if (!controller.signal.aborted) { setView(undefined); setRuns([]); setError(String(e)); }
      }
    }
    void read();
    const poll = window.setInterval(() => { if (!document.hidden) void read(); }, 5000);
    return () => { controller.abort(); window.clearInterval(poll); };
  }, [client, endpoint, refresh]);

  async function change(method: "POST" | "PATCH", settings?: { paused?: boolean; delivery_mode?: "silent" | "digest" }) {
    setBusy(true); setRunError("");
    try {
      setView(await client.write<Overview>(endpoint, method, settings));
      setRefresh(value => value + 1);
    } catch (e) {
      setRunError(String(e));
    } finally { setBusy(false); }
  }

  const verified = runs.filter((row, index, all) => row.verified
    && all.findIndex(other => other.verified && other.revision === row.revision) === index);
  const older = verified.find(row => row.revision === olderId) ?? verified[1];
  const newer = verified.find(row => row.revision === newerId) ?? verified[0];
  const aggregates = (row: Run) => row.tables.reduce((total, table) => ({
    rows: total.rows + table.rows, columns: total.columns + table.columns, missing: total.missing + table.missing_cells,
  }), { rows: 0, columns: 0, missing: 0 });
  const comparison = older && newer && older.revision !== newer.revision
    ? { before: aggregates(older), after: aggregates(newer) } : undefined;

  return <section className="dara-project-overview" aria-label="自动数据概览">
    <div className="dara-harness-row dara-project-overview-heading"><h4>自动数据概览</h4>
      <button type="button" className="dara-secondary" onClick={onClose}>收起概览</button></div>
    <p>后台检查这张表的已登记版本，自动核验行数、字段、空值和可展示的数值统计。</p>
    {!view && !error && <p role="status">正在读取自动概览…</p>}
    {error && <p role="alert">{error} <button type="button" className="dara-secondary"
      onClick={() => setRefresh(value => value + 1)}>重试读取</button></p>}
    {runError && <p role="alert">{runError}</p>}
    {view && <>
      <p role="status">{states[view.status] ?? "等待检查"}{view.revision !== undefined && view.revision !== null && " · 版本 " + view.revision}</p>
      {view.reason && reasons[view.reason] && <p>{reasons[view.reason]}</p>}
      {!view.registered && view.can_register && <button type="button" className="dara-primary" disabled={busy}
        onClick={() => void change("POST")}>启用自动概览</button>}
      {view.registered && <div className="dara-harness-row">
        <button type="button" className="dara-secondary" disabled={busy}
          onClick={() => void change("PATCH", { paused: !view.paused })}>{view.paused ? "恢复检查" : "暂停检查"}</button>
        <label>通知方式 <select value={view.delivery_mode ?? "digest"} disabled={busy}
          onChange={event => void change("PATCH", { delivery_mode: event.target.value as "silent" | "digest" })}>
          <option value="digest">符合条件时提醒</option><option value="silent">仅保存检查记录</option>
        </select></label></div>}
      {view.current?.verified && <>
        <p>当前版本 · {shown(aggregates(view.current).rows)} 行 · {shown(aggregates(view.current).columns)} 字段 · {shown(aggregates(view.current).missing)} 个空值</p>
        <MetricsTable metrics={view.current.metrics ?? []} />
      </>}
      {runs.length > 0 && <details><summary>历史检查与版本对照</summary>
        <ul>{runs.map(run => <li key={JSON.stringify([run.revision, run.at, run.status])}>
          版本 {run.revision} · {states[run.status] ?? "已记录"}{run.is_current ? " · 当前" : " · 历史"} · {stamp.format(new Date(run.at))}
          {run.verified && " · " + shown(aggregates(run).rows) + " 行 · " + shown(aggregates(run).missing) + " 个空值"}
          {reasons[run.reason] && " · " + reasons[run.reason]}
          {run.verified && !!run.metrics?.length && <details><summary>查看这版统计</summary><MetricsTable metrics={run.metrics} /></details>}
        </li>)}</ul>
        {older && newer && <>
          <div className="dara-harness-row">
            <label>对照版本 <select value={older.revision} onChange={event => setOlderId(Number(event.target.value))}>
              {verified.map(run => <option key={run.revision} value={run.revision}>版本 {run.revision}</option>)}
            </select></label>
            <label>另一版本 <select value={newer.revision} onChange={event => setNewerId(Number(event.target.value))}>
              {verified.map(run => <option key={run.revision} value={run.revision}>版本 {run.revision}</option>)}
            </select></label>
          </div>
          {comparison ? <div className="dara-data-grid"><table aria-label="已核验版本对照">
            <thead><tr><th>指标</th><th>版本 {older.revision}</th><th>版本 {newer.revision}</th></tr></thead>
            <tbody><tr><th scope="row">行数</th><td>{shown(comparison.before.rows)}</td><td>{shown(comparison.after.rows)}</td></tr>
              <tr><th scope="row">字段数</th><td>{shown(comparison.before.columns)}</td><td>{shown(comparison.after.columns)}</td></tr>
              <tr><th scope="row">空值数</th><td>{shown(comparison.before.missing)}</td><td>{shown(comparison.after.missing)}</td></tr>
              {(older.metrics ?? []).flatMap(before => {
                const after = newer.metrics?.find(field => field.table === before.table && field.field === before.field);
                if (!after) return [];
                return [<tr key={JSON.stringify([before.table,before.field])}><th scope="row">{before.field} · 均值</th>
                  <td>{shown(before.mean)}</td><td>{shown(after.mean)}</td></tr>];
              })}
            </tbody></table></div> : <p>请选择两个不同的版本。</p>}
        </>}
      </details>}
    </>}
  </section>;
}
