import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { BookOpen, CalendarCheck, ChevronLeft, Clock3, CloudSun, ExternalLink, Globe, Plus } from "lucide-react";
import { WeatherEditor } from "./HarnessWeatherEditor";
import { weatherScope, type WeatherSource } from "./harnessWeather";
import { Dialog } from "./components";
import { WebWatches } from "./HarnessAttentionPage";
import { HarnessScheduledSuggestions } from "./HarnessScheduledSuggestions";
import { key, pathId } from "./harnessClient";
import type { HarnessClient } from "./harnessClient";
import { daraMessagePath } from "./historyAnchor";
import "./harness-scheduled-tasks.css";

const base = "/me/scheduled-tasks";
const taskPath = (id: string) => base + "/" + pathId(id);
type PublicKind = "web_change" | "paper_search" | "web_search";
type Kind = PublicKind | "local_workspace";
type Repeat = "once" | "interval" | "daily" | "weekly";
type Schedule = { kind: Repeat; timezone: string; at?: string; interval_minutes?: number; local_time?: string; weekday?: number };
type Delivery = { web: boolean; feishu: boolean; send_local_time?: string | null };
export type ScheduleSpec = { name: string; instruction: string; kind: Kind;
  source: { url?: string; query?: string; lookback_days?: number; weather?: WeatherSource; briefing?: boolean };
  schedule: Schedule; delivery: Delivery; model_profile_id: string | null; use_preferences?: boolean };
type Group = "enabled" | "paused" | "completed";
type Spec = ScheduleSpec;
export type ScheduledTask = Spec & { id: string; status: Group; next_run_at: string | null; last_run_at?: string | null; last_status?: string };
type Task = ScheduledTask;
type Listing = { items: Task[]; can_schedule: boolean; unavailable_reason?: string | null;
  daily_weather?: 1; can_schedule_weather?: boolean; contextual_briefing?: 1 };
type Preview = { spec: Spec | null; needs_clarification: string | null };
type Source = { id?: string; title: string; url: string; published?: string };
type Run = { id: string; scheduled_at: string; created_at: string; status: string; summary: string;
  sources: Source[]; message_id?: string | null; delivery: { web: string; feishu: string };
  workspace_wait?: { conversation_id: string; wait_id: string } };
type Runs = { items: Run[]; next_before?: string | null };
type Profile = { id: string; name: string };
type Draft = { instruction: string; repeat: Repeat | "auto"; timezone: string; localDateTime: string; clock: string;
  interval: number; weekday: number; delivery: Delivery; modelId: string; usePreferences: boolean };
type Editor = { task?: Task; template?: PublicKind | "daily_weather" };
const kinds = { web_search: "网页搜索", web_change: "网页变化", paper_search: "论文推荐", local_workspace: "等待本机" } as const;
const repeats = { once: "仅一次", interval: "按间隔", daily: "每天", weekly: "每周" } as const;
const groups = { enabled: "已开启", paused: "已暂停", completed: "已完成" } as const;
const weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"];
const outcomes: Record<string, string> = {
  baseline: "已建立对照", unchanged: "没有新内容", changed: "发现变化", recommended: "找到新论文",
  searched: "找到网页来源", no_results: "没有匹配结果", error: "运行失败", skipped: "已跳过", paused: "已暂停",
  waiting_local: "等待原设备", submitted: "已交给原会话", revoked: "原授权已失效", expired: "本次已过期", cancelled: "已取消",
};
const channel: Record<string, string> = {
  sent: "平台已受理", succeeded: "平台已受理", failed: "投递失败", pending: "等待投递",
  unknown: "投递待核对", retry: "投递待核对", manual_confirmation_required: "投递待人工核对",
  blocked: "投递受限", suppressed: "已停止投递", skipped: "未投递", not_requested: "未选择", silent: "未触发通知",
};
const webChannel: Record<string, string> = {
  recorded: "Dara 已记录", scheduled: "Dara 待汇总", suppressed: "Dara 已停止投递", silent: "Dara 未触发通知", not_requested: "Dara 未选择",
};
const defaultZone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
const zones = [...new Set([defaultZone, "Asia/Shanghai", "UTC", ...(Intl.supportedValuesOf?.("timeZone") ?? [])])];

function errorText(problem: unknown) { return problem instanceof Error ? problem.message : "操作未完成，请重试。"; }
function safeLink(value?: string) {
  if (!value) return undefined;
  try {
    const url = new URL(value);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : undefined;
  } catch { return undefined; }
}

function dateValue(value?: string | null, timezone?: string) {
  if (!value) return "";
  const date = new Date(value);
  if (!Number.isFinite(date.valueOf())) return "";
  return new Intl.DateTimeFormat("zh-CN", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", timeZone: timezone }).format(date);
}

function localValue(date: Date, timezone: string) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-CA", {
    timeZone: timezone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).formatToParts(date).map(part => [part.type, part.value]));
  return parts.year + "-" + parts.month + "-" + parts.day + "T" + parts.hour + ":" + parts.minute;
}

function onceAt(local: string, timezone: string) {
  const rough = Date.parse(local + ":00Z");
  if (!Number.isFinite(rough)) throw new Error("请选择执行日期和时间。");
  // Try the offsets on either side of a transition and reject nonexistent or ambiguous wall-clock times.
  const offsets = new Set<number>();
  for (const day of [-1, 0, 1]) {
    const probe = rough + day * 86400000;
    offsets.add(Date.parse(localValue(new Date(probe), timezone) + ":00Z") - probe);
  }
  const matching = [...offsets].map(offset => new Date(rough - offset)).filter(date => localValue(date, timezone) === local);
  if (matching.length !== 1) throw new Error("这个时间遇到时区变更，请选择附近的其他时间。");
  return matching[0].toISOString();
}

function summary(schedule: Schedule) {
  if (schedule.kind === "once") return dateValue(schedule.at, schedule.timezone) || "仅一次";
  if (schedule.kind === "interval") return "每 " + schedule.interval_minutes + " 分钟";
  if (schedule.kind === "weekly") return weekdays[(schedule.weekday ?? 1) - 1] + " " + schedule.local_time;
  return "每天 " + schedule.local_time;
}

function initialDraft(task?: Spec, template?: Editor["template"]): Draft {
  const timezone = task?.schedule.timezone ?? defaultZone;
  return {
    instruction: task?.instruction ?? (template === "web_change" ? "关注这个公开网页，正文有变化时提醒我：" :
      template === "paper_search" ? "推荐近期 arXiv 上关于这个主题的新论文：" :
      template === "web_search" ? "定期搜索这个公开主题：" : ""),
    repeat: task?.schedule.kind ?? "auto", timezone,
    localDateTime: localValue(task?.schedule.at ? new Date(task.schedule.at) : new Date(Date.now() + 3600000), timezone),
    clock: task?.schedule.local_time ?? "09:00", interval: task?.schedule.interval_minutes ?? 240,
    weekday: task?.schedule.weekday ?? 1, delivery: task?.delivery ?? { web: true, feishu: false },
    modelId: task?.model_profile_id ?? "", usePreferences: task?.kind === "paper_search" && !!task.use_preferences,
  };
}

function settings(draft: Draft) {
  const { repeat: kind, timezone, interval, clock, weekday, localDateTime } = draft;
  const schedule: Schedule | null = kind === "auto" ? null : { kind, timezone };
  if (schedule) {
    if (kind === "once") schedule.at = onceAt(localDateTime, timezone);
    if (kind === "interval") schedule.interval_minutes = interval;
    if (kind === "daily" || kind === "weekly") schedule.local_time = clock;
    if (kind === "weekly") schedule.weekday = weekday;
  }
  const delivery = { web: draft.delivery.web, feishu: draft.delivery.feishu, ...(kind === "interval" && draft.delivery.send_local_time
    ? { send_local_time: draft.delivery.send_local_time } : {}) };
  if (!delivery.web && !delivery.feishu) throw new Error("请选择至少一种接收方式。");
  return { instruction: draft.instruction.trim(), schedule, delivery, model_profile_id: draft.modelId || null };
}

function EditorForm({ client, editor, close, onSaved, contextualBriefing }: {
  client: HarnessClient; editor: Editor; close: () => void; onSaved: (task: Task) => void; contextualBriefing: boolean;
}) {
  const [draft, setDraft] = useState(() => initialDraft(editor.task, editor.template));
  const [spec, setSpec] = useState<Spec | undefined>(editor.task);
  const [briefingPreferences, setBriefingPreferences] = useState(!!editor.task?.source.briefing && !!editor.task.use_preferences);
  const [profiles, setProfiles] = useState<Profile[]>([]);
  const [profilesIssue, setProfilesIssue] = useState("");
  const [busy, setBusy] = useState<"preview" | "save">();
  const [error, setError] = useState("");
  const operation = useRef(false);
  const trigger = useRef<HTMLHeadingElement>(null);
  const submission = useRef<{ body: string; id: string } | null>(null);
  useEffect(() => {
    const abort = new AbortController();
    void client.get<{ items: Profile[] }>("/me/model/profiles", abort.signal).then(value => {
      if (!abort.signal.aborted) setProfiles(value.items);
    }).catch(problem => { if (!abort.signal.aborted) setProfilesIssue(errorText(problem)); });
    return () => abort.abort();
  }, [client]);

  function patch(next: Partial<Draft>, needsReview = false) {
    setDraft(value => ({ ...value, ...next }));
    if (needsReview) {
      setSpec(undefined);
      setBriefingPreferences(false);
    }
    setError("");
  }
  async function submit(event: FormEvent<HTMLFormElement>, intent: "preview" | "save") {
    event.preventDefault();
    if (operation.current) return;
    operation.current = true; setBusy(intent); setError("");
    try {
      const input = settings(draft);
      if (intent === "preview") {
        const result = await client.write<Preview>(base + "/preview", "POST", input);
        if (!result.spec) {
          setSpec(undefined);
          setError(result.needs_clarification || "请补充任务主题或公开网页地址。");
          return;
        }
        const source = { ...result.spec.source };
        delete source.briefing;
        setSpec({ ...result.spec, source });
        setBriefingPreferences(false);
        if (draft.repeat === "auto") setDraft(initialDraft(result.spec));
        window.requestAnimationFrame(() => trigger.current?.focus());
      } else if (spec) {
        const { kind, name, source } = spec;
        const usePreferences = kind === "paper_search" ? draft.usePreferences
          : kind === "web_search" && source.briefing === true && briefingPreferences;
        const plan = { ...input, schedule: input.schedule ?? spec.schedule, kind, name, source,
          use_preferences: usePreferences };
        const body = JSON.stringify(plan);
        if (source.briefing && !editor.task && submission.current?.body !== body) {
          submission.current = { body, id: key() };
        }
        const result = await client.write<Task>(editor.task ? taskPath(editor.task.id) : base,
          editor.task ? "PATCH" : "POST", plan, source.briefing && !editor.task ? submission.current?.id : undefined);
        onSaved(result);
      }
    } catch (problem) { setError(errorText(problem)); }
    finally { operation.current = false; setBusy(undefined); }
  }

  return <Dialog title={editor.task ? "编辑定时任务" : "新建定时任务"}
    className="dara-scheduled-dialog" close={() => { if (!operation.current) close(); }}>
    <form className="dara-scheduled-editor" onSubmit={event => {
      const submitter = (event.nativeEvent as SubmitEvent).submitter as HTMLButtonElement | null;
      void submit(event, submitter?.value === "save" ? "save" : "preview");
    }}>
      <fieldset disabled={!!busy} className="dara-scheduled-editor-fields">
        <label htmlFor="dara-scheduled-instructions">说明</label>
        <textarea id="dara-scheduled-instructions" required rows={4} maxLength={1500} value={draft.instruction}
          placeholder="例如：每周一上午 9:00 搜索旧自行车保养的新资料。"
          onChange={event => patch({ instruction: event.target.value }, true)} autoFocus />
        <div className="dara-scheduled-editor-group">
          <label className="dara-scheduled-control">重复<select aria-label="重复" value={draft.repeat} onChange={event => {
            const repeat = event.target.value as Draft["repeat"];
            patch({ repeat }, repeat === "auto");
          }}>
            <option value="auto">从说明中识别</option>
            {Object.entries(repeats).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
          </select></label>
          {draft.repeat === "once" && <label className="dara-scheduled-control">执行时间
            <input type="datetime-local" value={draft.localDateTime} required onChange={event => patch({ localDateTime: event.target.value })} /></label>}
          {draft.repeat === "interval" && <label className="dara-scheduled-control">检查间隔（分钟）
            <input type="number" value={draft.interval || ""} min={15} max={10080} required onChange={event => patch({ interval: Number(event.target.value) })} /></label>}
          {draft.repeat === "weekly" && <label className="dara-scheduled-control">星期
            <select aria-label="星期" value={draft.weekday} onChange={event => patch({ weekday: Number(event.target.value) })}>{weekdays.map((day, i) =>
              <option key={day} value={i + 1}>{day}</option>)}</select></label>}
          {(draft.repeat === "weekly" || draft.repeat === "daily") && <label className="dara-scheduled-control">执行时间
            <input type="time" value={draft.clock} required onChange={event => patch({ clock: event.target.value })} /></label>}
          {draft.repeat !== "auto" && <label className="dara-scheduled-control">时区<select aria-label="时区" value={draft.timezone} onChange={event => patch({ timezone: event.target.value })}>
            {[...new Set([draft.timezone, ...zones])].map(value => <option key={value} value={value}>{value === "Asia/Shanghai" ? "中国时间（Asia/Shanghai）" : value}</option>)}
          </select></label>}
        </div>
        <details className="dara-scheduled-advanced">
          <summary>高级设置</summary>
          <div className="dara-scheduled-editor-group">
            <div className="dara-scheduled-control"><span>通知</span><div className="dara-scheduled-checks">
              <label><input type="checkbox" checked={draft.delivery.web} onChange={event => patch({ delivery: { ...draft.delivery, web: event.target.checked } })} />Dara 会话</label>
              <label><input type="checkbox" checked={draft.delivery.feishu} onChange={event => patch({ delivery: { ...draft.delivery, feishu: event.target.checked } })} />本人飞书</label>
            </div></div>
            {draft.repeat === "interval" && <label className="dara-scheduled-control">每天汇总通知时间（可选）
              <input type="time" value={draft.delivery.send_local_time ?? ""} onChange={event => patch({
                delivery: { ...draft.delivery, send_local_time: event.target.value || null },
              })} /></label>}
            <label className="dara-scheduled-control">模型<select aria-label="模型" value={draft.modelId}
              onChange={event => patch({ modelId: event.target.value }, true)}>
              <option value="">跟随当前配置</option>
              {draft.modelId && !profiles.some(profile => profile.id === draft.modelId) &&
                <option value={draft.modelId}>原配置不可用，请重新选择</option>}
              {profiles.map(profile => <option key={profile.id} value={profile.id}>{profile.name}</option>)}
            </select></label>
            {spec?.kind === "paper_search" && <label className="dara-scheduled-control">用已确认的手工偏好推荐论文
              <input type="checkbox" checked={draft.usePreferences} onChange={event => patch({ usePreferences: event.target.checked })} />
            </label>}
          </div>
          {profilesIssue && <p className="dara-scheduled-muted">暂时无法读取已保存的模型。{profilesIssue}</p>}
        </details>
        {spec && <section className="dara-scheduled-preview" aria-labelledby="dara-scheduled-plan">
          <h3 id="dara-scheduled-plan" ref={trigger} tabIndex={-1}>任务计划</h3>
          <p className="dara-scheduled-muted">核对识别结果，保存后才会开始执行。</p>
          <label className="dara-scheduled-control">名称<input required maxLength={120} value={spec.name}
            onChange={event => setSpec({ ...spec, name: event.target.value })} /></label>
          <label className="dara-scheduled-control">任务类型<select aria-label="任务类型" value={spec.kind} onChange={event => {
            const kind = event.target.value as PublicKind;
            setBriefingPreferences(false);
            patch({ usePreferences: false });
            setSpec({ ...spec, kind, source: kind === "web_change" ? { url: "" } : {
              query: "", ...(kind === "paper_search" && { lookback_days: 7 }),
            } });
          }}>{Object.entries(kinds).filter(([value]) => value !== "local_workspace")
            .map(([value, text]) => <option key={value} value={value}>{text}</option>)}</select></label>
          {spec.kind === "web_change" ? <label className="dara-scheduled-control">公开网页地址<input type="url" required
            value={spec.source.url ?? ""} maxLength={2048} placeholder="https://…" onChange={event => setSpec({ ...spec, source: { url: event.target.value } })} /></label> :
            <><label className="dara-scheduled-control">{spec.kind === "paper_search" ? "arXiv 搜索主题" : "公开搜索主题"}<input required value={spec.source.query ?? ""} maxLength={180}
              onChange={event => setSpec({ ...spec, source: { ...spec.source, query: event.target.value } })} /></label>
            {spec.kind === "paper_search" && <label className="dara-scheduled-control">检索最近几天<input type="number" min={1} max={90} required
              value={spec.source.lookback_days ?? 7} onChange={event => setSpec({ ...spec,
                source: { ...spec.source, lookback_days: Number(event.target.value) },
              })} /></label>}</>}
          {contextualBriefing && spec.kind === "web_search" && !spec.delivery.send_local_time && !spec.source.weather && <div className="dara-scheduled-briefing">
            <label>
              <input type="checkbox" checked={spec.source.briefing === true} onChange={event => {
                const source = { ...spec.source };
                if (event.target.checked) source.briefing = true;
                else {
                  delete source.briefing;
                  setBriefingPreferences(false);
                }
                setSpec({ ...spec, source });
              }} />每期重新核实并给建议
            </label>
            {spec.source.briefing === true && <>
              <label>
                <input type="checkbox" checked={briefingPreferences}
                  onChange={event => setBriefingPreferences(event.target.checked)}
                  aria-describedby="dara-briefing-privacy" />允许用已确认的个人偏好筛选建议
              </label>
              <p id="dara-briefing-privacy" className="dara-scheduled-muted">个人偏好仅用于筛选建议，不会发送给搜索引擎。</p>
            </>}
          </div>}
        </section>}
      </fieldset>
      {error && <p role="alert" className="dara-danger-text">{error}</p>}
      <footer className="dara-scheduled-actions">
        <button type="button" className="dara-secondary" onClick={close} disabled={!!busy}>取消</button>
        <button type="submit" value="preview" formNoValidate={!!spec} className={spec ? "dara-secondary" : "dara-primary"}
          disabled={!!busy || !draft.instruction.trim()}>{busy === "preview" ? "正在理解…" : spec ? "重新理解" : "理解说明"}</button>
        {spec && <button type="submit" value="save" className="dara-primary" disabled={!!busy || !draft.instruction.trim()}>
          {busy === "save" ? "正在保存…" : editor.task ? "保存修改" : "创建任务"}</button>}
      </footer>
    </form>
  </Dialog>;
}

function useRuns(client: HarnessClient, taskId: string, revision: number) {
  const [loaded, setLoaded] = useState<Runs>();
  const [older, setOlder] = useState<Runs>();
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const alive = useRef(false);
  useEffect(() => {
    alive.current = true;
    const abort = new AbortController();
    let timer = 0;
    async function refresh() {
      try {
        const result = await client.get<Runs>(taskPath(taskId) + "/runs?limit=20", abort.signal);
        if (!abort.signal.aborted) { setLoaded(result); setError(""); }
      } catch (problem) { if (!abort.signal.aborted) setError(errorText(problem)); }
      finally {
        if (!abort.signal.aborted) timer = window.setTimeout(() => { if (!document.hidden) void refresh(); else timer = window.setTimeout(wake, 30000); }, 15000);
      }
    }
    function wake() { if (!abort.signal.aborted) void refresh(); }
    void refresh();
    return () => { alive.current = false; abort.abort(); window.clearTimeout(timer); };
  }, [client, taskId, revision, retry]);
  const next = older ? older.next_before : loaded?.next_before;
  async function more() {
    if (!next || loadingMore) return;
    setLoadingMore(true);
    try {
      const result = await client.get<Runs>(taskPath(taskId) + "/runs?limit=20&before=" + pathId(next));
      if (alive.current) setOlder(value => ({ items: [...(value?.items ?? []), ...result.items], next_before: result.next_before }));
    } catch (problem) { if (alive.current) setError(errorText(problem)); }
    finally { if (alive.current) setLoadingMore(false); }
  }
  const items = [...new Map([...(loaded?.items ?? []), ...(older?.items ?? [])].map(item => [item.id, item])).values()];
  return { items, loaded: !!loaded, next, error, retry: () => setRetry(n => n + 1), more, loadingMore };
}

function TaskDetails({ task, client, revision, edit, pause, remove, back, disabled, openMessage }: {
  task: Task; client: HarnessClient; revision: number; edit: () => void; pause: () => void; remove: () => void;
  back: () => void; disabled: boolean; openMessage: (id: string) => void;
}) {
  const runs = useRuns(client, task.id, revision);
  const address = safeLink(task.source.url);
  return <section className="dara-scheduled-detail" aria-label={task.name}>
    <header className="dara-scheduled-detail-head">
      <button type="button" className="dara-secondary dara-scheduled-back" onClick={back}><ChevronLeft size={15} />任务列表</button>
      <div><p className="dara-scheduled-muted">{task.source.weather ? "每日天气" : kinds[task.kind]} · {task.kind === "local_workspace" && task.status === "completed"
        ? "已到计划时间" : groups[task.status]}</p><h2>{task.name}</h2></div>
      <div className="dara-scheduled-actions">
        {task.status !== "completed" && <button type="button" disabled={disabled} className="dara-secondary" onClick={pause}>
          {task.status === "paused" ? "恢复" : "暂停"}</button>}
        {task.kind !== "local_workspace" && <button type="button" disabled={disabled} className="dara-secondary" onClick={edit}>编辑</button>}
        <button type="button" disabled={disabled} className="dara-secondary" onClick={remove}>删除</button>
      </div>
    </header>
    <div className="dara-scheduled-plan-info"><p>{task.instruction}</p>
      {address && <a href={address} target="_blank" rel="noreferrer">{address} <ExternalLink size={13} /></a>}
      {task.kind === "paper_search" && task.source.query && <p className="dara-scheduled-muted">arXiv · {task.source.query} · 最近 {task.source.lookback_days} 天</p>}
      {task.source.weather ? <p className="dara-scheduled-muted">{weatherScope(task.source.weather, !!task.use_preferences)}</p>
        : task.kind === "web_search" && task.source.query && <p className="dara-scheduled-muted">{task.source.query}</p>}
      {task.kind === "web_search" && !task.source.weather && task.source.briefing && <p className="dara-scheduled-muted">
        每期重新核实并给建议{task.use_preferences && " · 使用已确认的个人偏好"}
      </p>}
      <p className="dara-scheduled-muted"><Clock3 size={14} /> {summary(task.schedule)} · {task.schedule.timezone}
        {task.delivery.send_local_time && " · " + task.delivery.send_local_time + " 汇总通知"}</p>
      {task.next_run_at && task.status === "enabled" &&
        <p className="dara-scheduled-muted">下次执行 {dateValue(task.next_run_at, task.schedule.timezone)}</p>}
    </div>
    <div className="dara-scheduled-runs">
      <h3>运行记录</h3>
      {runs.error && <p role="alert">{runs.error} <button type="button" className="dara-secondary" onClick={runs.retry}>重试</button></p>}
      {!runs.loaded && !runs.error && <p role="status">正在读取运行记录…</p>}
      {runs.loaded && !runs.items.length && <p className="dara-scheduled-muted">还没有运行记录。</p>}
      {runs.items.length > 0 && <ol>{runs.items.map(run => <li key={run.id}>
        <div className="dara-scheduled-run-top"><strong>{outcomes[run.status] ?? run.status}</strong>
          <time dateTime={run.created_at}>{dateValue(run.created_at, task.schedule.timezone)}</time></div>
        <p>{run.summary}</p>
        {run.workspace_wait && <Link to={"/chat/" + pathId(run.workspace_wait.conversation_id) +
          "?message=" + pathId(run.workspace_wait.wait_id + ":assistant")}>打开原会话</Link>}
        {run.sources.length > 0 && <ul>{run.sources.map(source => {
          const url = safeLink(source.url);
          return <li key={source.id || source.url}>{url ? <a href={url} target="_blank" rel="noreferrer">
            {source.title} <ExternalLink size={12} /></a> : source.title}</li>;
        })}</ul>}
        <div className="dara-scheduled-run-top">
          <small className="dara-scheduled-muted">{webChannel[run.delivery.web] ?? "Dara 状态未知"}
            {" · 飞书" + (channel[run.delivery.feishu] ?? "状态未知")}</small>
          {run.message_id && <Link to={daraMessagePath(run.message_id)}
            onClick={event => { if (!event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
              event.preventDefault(); openMessage(run.message_id!);
            } }}>在 Dara 中查看</Link>}
        </div>
      </li>)}</ol>}
      {runs.next && <button type="button" className="dara-secondary" disabled={runs.loadingMore} onClick={() => { void runs.more(); }}>加载更早记录</button>}
    </div>
  </section>;
}

export function HarnessScheduledTasks({ client, openMessage }: { client: HarnessClient; openMessage: (id: string) => void }) {
  const [searchParams, setSearchParams] = useSearchParams();
  const weatherFromChat = searchParams.get("new") === "weather";
  const taskFromLink = searchParams.get("task") ?? undefined;
  const [listing, setListing] = useState<Listing>();
  const [selected, setSelected] = useState(taskFromLink);
  const [manualEditor, setEditor] = useState<Editor>();
  const canScheduleWeather = listing?.daily_weather === 1 && (listing.can_schedule_weather ?? listing.can_schedule);
  const editor = manualEditor ?? (weatherFromChat && canScheduleWeather ? { template: "daily_weather" as const } : undefined);
  const [deleteTask, setDeleteTask] = useState<Task>();
  const [error, setError] = useState("");
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  const [mobileDetail, setMobileDetail] = useState(!!taskFromLink);
  const change = useRef(false);
  const detail = listing?.items.find(task => task.id === selected);
  useEffect(() => {
    const abort = new AbortController();
    let timer = 0;
    let reading = false;
    async function read() {
      window.clearTimeout(timer);
      if (reading || document.hidden) return;
      reading = true;
      try {
        const data = await client.get<Listing>(base, abort.signal);
        if (!abort.signal.aborted && !change.current) { setListing(data); setError(""); }
      } catch (problem) { if (!abort.signal.aborted) setError(errorText(problem)); }
      finally {
        reading = false;
        if (!abort.signal.aborted && !document.hidden) timer = window.setTimeout(() => { void read(); }, 15000);
      }
    }
    void read();
    function onVisibility() { void read(); }
    document.addEventListener("visibilitychange", onVisibility);
    return () => { abort.abort(); window.clearTimeout(timer); document.removeEventListener("visibilitychange", onVisibility); };
  }, [client, revision]);

  function closeEditor() {
    setEditor(undefined);
    if (weatherFromChat) {
      const next = new URLSearchParams(searchParams);
      next.delete("new");
      setSearchParams(next, { replace: true });
    }
  }

  function update(task: Task) {
    setListing(value => value && { ...value, items: [task, ...value.items.filter(item => item.id !== task.id)] });
    setSelected(task.id); closeEditor(); setMobileDetail(true); setRevision(value => value + 1);
  }
  async function mutate(task: Task, mode: "pause" | "delete") {
    if (change.current) return;
    change.current = true; setBusy(true); setActionError("");
    try {
      if (mode === "pause") update(await client.write<Task>(taskPath(task.id), "PATCH", { paused: task.status !== "paused" }));
      else {
        await client.write(taskPath(task.id), "DELETE");
        setListing(value => value && { ...value, items: value.items.filter(item => item.id !== task.id) });
        setDeleteTask(undefined); setSelected(undefined); setMobileDetail(false); setRevision(value => value + 1);
      }
    } catch (problem) { setActionError(errorText(problem)); }
    finally { change.current = false; setBusy(false); }
  }

  return <section className="dara-scheduled-page" aria-label="定时任务" data-detail={!!detail && mobileDetail}>
    <div className="dara-scheduled-list">
      <div className="dara-scheduled-list-head"><h1>任务列表</h1>
        <button type="button" className="dara-primary" disabled={!listing?.can_schedule || busy} onClick={() => setEditor({})}>
          <Plus size={16} />新建任务</button>
      </div>
      {listing?.daily_weather === 1 && <button type="button" className="dara-secondary dara-scheduled-weather-entry"
        disabled={!canScheduleWeather || busy} onClick={() => setEditor({ template: "daily_weather" })}>
        <CloudSun size={17} />每日天气</button>}
      {error && <p role="alert">{error} <button type="button" className="dara-secondary" onClick={() => setRevision(v => v + 1)}>重新读取</button></p>}
      {!listing && !error && <p role="status">正在读取任务…</p>}
      {listing?.unavailable_reason && <p role="status" className="dara-scheduled-muted">{listing.unavailable_reason}</p>}
      {weatherFromChat && listing && !canScheduleWeather && <p role="status" className="dara-scheduled-muted">当前环境无法创建每日天气。</p>}
      {listing && Object.entries(groups).map(([value, label]) => {
        const tasks = listing.items.filter(task => task.status === value);
        return <section className="dara-scheduled-group" key={value} aria-label={label}><h2>{label}</h2>
          {tasks.length ? <ul>{tasks.map(task => <li key={task.id}>
            <button type="button" aria-pressed={detail?.id === task.id} onClick={() => {
              setSelected(task.id); setMobileDetail(true); setActionError("");
            }}><span>{task.name}</span><small>{task.status === "completed" ? (dateValue(task.last_run_at, task.schedule.timezone) || "已完成") : summary(task.schedule)}</small></button>
          </li>)}</ul> : <p>暂无任务</p>}</section>;
      })}
      <Link to="/watches" className="dara-scheduled-watches">管理数据与网页关注</Link>
    </div>
    <div className="dara-scheduled-content" data-selected={!!detail}>
      {detail ? <TaskDetails key={detail.id} task={detail} client={client} revision={revision} disabled={busy}
        edit={() => setEditor({ task: detail })} pause={() => { void mutate(detail, "pause"); }}
        remove={() => { setActionError(""); setDeleteTask(detail); }} back={() => setMobileDetail(false)} openMessage={openMessage} /> :
        <section className="dara-scheduled-overview">
          <CalendarCheck size={30} aria-hidden="true" /><h2>安排任务</h2>
          <p>网页关闭后，Dara 仍会按已保存的计划检查网页或推荐论文。</p>
          <div className="dara-scheduled-templates">
            <button type="button" className="dara-secondary" disabled={!listing?.can_schedule} onClick={() => setEditor({ template: "web_search" })}>
              <Globe size={18} /><span><strong>定期搜索网页</strong><small>搜索公开主题并附可打开的来源。</small></span></button>
            <button type="button" className="dara-secondary" disabled={!listing?.can_schedule} onClick={() => setEditor({ template: "web_change" })}>
              <Globe size={18} /><span><strong>关注网页变化</strong><small>定期检查公开网页的正文。</small></span></button>
            <button type="button" className="dara-secondary" disabled={!listing?.can_schedule} onClick={() => setEditor({ template: "paper_search" })}>
              <BookOpen size={18} /><span><strong>定期推荐论文</strong><small>从 arXiv 查找指定主题的新论文。</small></span></button>
          </div>
          <HarnessScheduledSuggestions client={client} />
          <details className="dara-scheduled-legacy"><summary>原有定时网页</summary><WebWatches client={client} /></details>
        </section>}
      {!deleteTask && actionError && <p role="alert" className="dara-scheduled-action-error">{actionError}</p>}
    </div>
    {editor && (editor.template === "daily_weather" || editor.task?.source.weather
      ? <WeatherEditor task={editor.task} client={client} zones={zones} defaultZone={defaultZone} close={closeEditor} onSaved={update} />
      : <EditorForm editor={editor} client={client} close={closeEditor} onSaved={update}
        contextualBriefing={listing?.contextual_briefing === 1} />)}
    {deleteTask && <Dialog title="删除定时任务" className="dara-scheduled-dialog dara-scheduled-confirm" close={() => { if (!busy) setDeleteTask(undefined); }}>
      <section className="dara-scheduled-delete">
        <p>删除「{deleteTask.name}」和它的运行记录？</p>
        {actionError && <p role="alert" className="dara-danger-text">{actionError}</p>}
        <footer className="dara-scheduled-actions">
          <button type="button" className="dara-secondary" disabled={busy} onClick={() => setDeleteTask(undefined)}>取消</button>
          <button type="button" className="dara-secondary dara-danger-text" disabled={busy}
            onClick={() => { void mutate(deleteTask, "delete"); }}>确认删除</button>
        </footer>
      </section>
    </Dialog>}
  </section>;
}
