import { useEffect, useRef, useState } from "react";
import { ExternalLink, Globe, Plus } from "lucide-react";
import { Dialog } from "./components";
import { HarnessTransformWatches } from "./HarnessTransformWatches";
import { HarnessWatchSettings } from "./HarnessWatchSettings";
import { pathId } from "./harnessClient";
import type { HarnessClient } from "./harnessClient";
import "./harness-attention.css";

type Change = { id: string; created_at: string; title: string; summary: string; delivery_status: string };
type Rule = {
  id: string; name: string; url: string; interval_minutes: number; paused: boolean;
  next_check_at: string | null; last_checked_at: string | null; last_changed_at: string | null;
  last_error: string | null; last_status: string; latest_change: Change | null;
};
type Rules = { items: Rule[]; allowed_intervals: number[]; can_schedule: boolean; unavailable_reason?: string };
type Panel = { action: "add" } | { action: "edit" | "delete" | "history"; rule: Rule };
const base = "/me/web-watches";
const path = (id: string) => base + "/" + pathId(id);
const frequencies: Record<number, string> = { 15: "每 15 分钟", 60: "每小时", 360: "每 6 小时", 1440: "每天" };
const checks: Record<string, string> = {
  pending: "等待首次检查", baseline: "已建立对照", unchanged: "没有变化", changed: "发现变化", error: "检查失败",
};
const deliveries: Record<string, string> = {
  pending: "等待发送", sent: "飞书已发送", skipped: "保存在 Dara", failed: "飞书发送失败",
  unknown: "投递待确认", manual_confirmation_required: "投递待确认",
};
const dateFormat = new Intl.DateTimeFormat("zh-CN", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

function clock(value: string) {
  return <time dateTime={value}>{dateFormat.format(new Date(value))}</time>;
}

function errorMessage(error: unknown) { return error instanceof Error ? error.message : "操作未完成，请重试。"; }

function Changes({ client, rule }: { client: HarnessClient; rule: Rule }) {
  const [items, setItems] = useState<Change[]>();
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    const query = new URLSearchParams({ watch_id: rule.id, limit: "20" });
    void client.get<{items: Change[]}>(base + "/history?" + query, controller.signal).then(result => {
      if (!controller.signal.aborted) setItems(result.items);
    }).catch(problem => { if (!controller.signal.aborted) setError(errorMessage(problem)); });
    return () => controller.abort();
  }, [client, rule.id]);
  if (error) return <p role="alert">{error}</p>;
  if (!items) return <p role="status">正在读取变化记录…</p>;
  return items.length ? <ol className="dara-attention-history">{items.map(change => <li key={change.id}>
    <strong>{change.title}</strong><p>{change.summary}</p><small>{clock(change.created_at)} · {deliveries[change.delivery_status] ?? "已记录"}</small>
  </li>)}</ol> : <p>还没有发现网页变化。</p>;
}

export function WebWatches({ client }: { client: HarnessClient }) {
  const [rules, setRules] = useState<Rules>();
  const [panel, setPanel] = useState<Panel>();
  const [loadError, setLoadError] = useState("");
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const version = useRef(0);
  const saving = useRef(false);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let reading = false;
    async function read() {
      clearTimeout(timer);
      if (reading || document.hidden) return;
      const snapshot = version.current;
      reading = true;
      try {
        const result = await client.get<Rules>(base, AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]));
        if (!controller.signal.aborted && snapshot === version.current && !saving.current) {
          setRules(result); setLoadError("");
        }
      } catch (error) {
        if (!controller.signal.aborted && snapshot === version.current) setLoadError(errorMessage(error));
      } finally {
        reading = false;
        if (!controller.signal.aborted && !document.hidden) timer = setTimeout(read, 30000);
      }
    }
    void read();
    document.addEventListener("visibilitychange", read);
    return () => { controller.abort(); clearTimeout(timer); document.removeEventListener("visibilitychange", read); };
  }, [client, refresh]);

  function open(next?: Panel) {
    if (saving.current) return;
    setActionError(""); setPanel(next);
  }

  async function change(method: "POST" | "PATCH" | "DELETE", rule?: Rule, data?: object) {
    if (saving.current) return;
    saving.current = true; version.current++; setBusy(true); setActionError("");
    try {
      const result = await client.write<Rule | { deleted: true }>(rule ? path(rule.id) : base, method, data);
      setRules(old => {
        if (!old) return old;
        if ("deleted" in result) return { ...old, items: old.items.filter(item => item.id !== rule?.id) };
        return { ...old, items: rule ? old.items.map(item => item.id === result.id ? result : item) : [result, ...old.items] };
      });
      setPanel(undefined);
      setRefresh(value => value + 1);
    } catch (error) { setActionError(errorMessage(error)); }
    finally { saving.current = false; setBusy(false); }
  }
  const edit = panel?.action === "edit" ? panel.rule : undefined;
  return <section className="dara-web-watches" aria-label="定时网页">
    <header className="dara-attention-heading"><div><h2>定时网页</h2>
      <p>首次检查建立对照，之后网页内容有变化时提醒你。</p></div>
      <button type="button" className="dara-primary" disabled={!rules?.can_schedule || busy} onClick={() => open({action: "add"})}><Plus size={16}/>添加网页</button>
    </header>
    {loadError && <p role="alert">{loadError} <button className="dara-secondary" onClick={() => setRefresh(v => v + 1)}>重新加载</button></p>}
    {!rules && !loadError && <p role="status">正在读取网页关注…</p>}
    {rules?.unavailable_reason && <p role="status">{rules.unavailable_reason}</p>}
    {rules?.can_schedule && rules.items.length === 0 && <p className="dara-attention-empty">还没有关注的网页。</p>}
    {rules?.items.map(rule => <article className="dara-web-rule" key={rule.id} aria-label={rule.name}>
      <div className="dara-web-rule-head"><Globe size={18} aria-hidden="true"/><div>
        <h3>{rule.name}</h3><a href={rule.url} target="_blank" rel="noreferrer">{rule.url} <ExternalLink size={12}/></a>
      </div><span>{rule.paused ? "已暂停" : frequencies[rule.interval_minutes] ?? ("每 " + rule.interval_minutes + " 分钟")}</span></div>
      <div className="dara-web-check">
        <span>{rule.last_checked_at ? <>上次检查 {clock(rule.last_checked_at)} · {checks[rule.last_status] ?? "已检查"}</> : rules.can_schedule && !rule.paused ? "等待首次检查" : "尚无检查记录"}</span>
        {rules.can_schedule && !rule.paused && rule.next_check_at && <span>下次检查 {clock(rule.next_check_at)}</span>}
      </div>
      {rule.last_error && <p className="dara-watch-report">{rule.last_error}</p>}
      {rule.latest_change && <p className="dara-watch-report">{rule.latest_change.summary}</p>}
      <div className="dara-web-controls"><button type="button" className="dara-secondary" onClick={() => open({action:"history",rule})}>变化记录</button>
        <button type="button" className="dara-secondary" disabled={busy || (rule.paused && !rules.can_schedule)} onClick={() => { void change("PATCH", rule, {paused: !rule.paused}); }}>{rule.paused ? "恢复" : "暂停"}</button>
        <button type="button" className="dara-secondary" disabled={busy} onClick={() => open({action:"edit",rule})}>编辑</button>
        <button type="button" className="dara-secondary" disabled={busy} onClick={() => open({action:"delete",rule})}>删除</button></div>
    </article>)}
    {!panel && actionError && <p role="alert">{actionError}</p>}
    {panel && <Dialog title={{add:"添加网页关注",edit:"编辑网页关注",delete:"删除网页关注",history:"变化记录"}[panel.action]}
      className="dara-web-watch-dialog" close={() => open()}>
      {(panel.action === "add" || panel.action === "edit") && <form className="dara-dialog-form" onSubmit={event => {
        event.preventDefault();
        const form = new FormData(event.currentTarget);
        const name = String(form.get("name")).trim();
        const interval_minutes = Number(form.get("interval"));
        if (edit) void change("PATCH", edit, {name, interval_minutes});
        else void change("POST", undefined, {name, interval_minutes, url: String(form.get("url")).trim()});
      }}>
        <label>名称<input name="name" maxLength={120} defaultValue={edit?.name} placeholder="例如：实验室公告" required /></label>
        <label>网页地址<input type="url" name="url" maxLength={2048} placeholder="https://…" defaultValue={edit?.url} readOnly={!!edit} required /></label>
        {!edit && <small>填写可以公开访问的 HTTPS 网页。</small>}
        <label>检查频率<select name="interval" defaultValue={edit?.interval_minutes ?? (rules?.allowed_intervals.includes(60) ? 60 : rules?.allowed_intervals[0])}>
          {rules?.allowed_intervals.map(minutes => <option key={minutes} value={minutes}>{frequencies[minutes] ?? ("每 " + minutes + " 分钟")}</option>)}</select></label>
        <button type="submit" className="dara-primary" disabled={busy}>{edit ? "保存修改" : "开始关注"}</button>
      </form>}
      {panel.action === "history" && <Changes client={client} rule={panel.rule} />}
      {panel.action === "delete" && <><p>删除「{panel.rule.name}」及其变化记录？</p><div className="dara-web-controls">
        <button type="button" className="dara-secondary" onClick={() => open()}>取消</button>
        <button type="button" className="dara-primary dara-confirm-delete" disabled={busy} onClick={() => { void change("DELETE", panel.rule); }}>确认删除</button></div></>}
      {actionError && <p role="alert">{actionError}</p>}
    </Dialog>}
  </section>;
}

export function HarnessAttentionPage({client, dara}: {client: HarnessClient; dara?: string}) {
  return <section className="dara-attention-page" aria-label="关注工作区"><div className="dara-attention-inner">
    <HarnessTransformWatches client={client} /><WebWatches client={client} /><HarnessWatchSettings client={client} dara={dara} />
  </div></section>;
}
