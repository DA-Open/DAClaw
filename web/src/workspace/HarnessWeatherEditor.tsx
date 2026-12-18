import { useRef, useState, type FormEvent } from "react";
import { Dialog } from "./components";
import { key, pathId, type HarnessClient } from "./harnessClient";
import type { ScheduleSpec, ScheduledTask } from "./HarnessScheduledTasks";
import { weatherCity, weatherScope } from "./harnessWeather";
export function WeatherEditor({ task, client, zones, defaultZone, close, onSaved }: {
  task?: ScheduledTask; client: HarnessClient; zones: string[]; defaultZone: string;
  close: () => void; onSaved: (task: ScheduledTask) => void;
}) {
  const weather = task?.source.weather;
  const [draft, setDraft] = useState(() => ({
    name: task?.name ?? "", city: weather?.city ?? "",
    clock: task?.schedule.local_time ?? "08:00", timezone: task?.schedule.timezone ?? defaultZone,
    activities: weather?.activities ?? false, usePreferences: !!task?.use_preferences && !!weather?.activities,
    quiet: !!weather?.quiet_start && !!weather.quiet_end,
    quiet_start: weather?.quiet_start ?? "22:00", quiet_end: weather?.quiet_end ?? "07:00",
    web: task?.delivery.web ?? true, feishu: task?.delivery.feishu ?? false,
  }));
  const [review, setReview] = useState<{ spec: ScheduleSpec; idempotency?: string }>();
  const plan = review?.spec;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const saving = useRef(false);
  const preview = useRef<HTMLHeadingElement>(null);

  function patch(next: Partial<typeof draft>) {
    setDraft(value => ({ ...value, ...next }));
    setReview(undefined);
    setError("");
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saving.current) return;
    setError("");
    if (!plan) {
      try {
        const city = weatherCity(draft.city);
        if (!draft.web && !draft.feishu) throw new Error("请选择至少一种接收方式。");
        if (draft.quiet) {
          const { quiet_start: start, quiet_end: end, clock } = draft;
          if (start === end) throw new Error("静默开始和结束时间需要不同。");
          const duringQuiet = start < end ? start <= clock && clock < end : clock >= start || clock < end;
          if (duringQuiet) throw new Error("请选择静默时段以外的投递时间。");
        }
        const spec: ScheduleSpec = {
          kind: "web_search", name: draft.name.trim() || city + "每日天气",
          instruction: "每天查询" + city + "的天气",
          source: { query: city + "天气", weather: { city, activities: draft.activities,
            ...(draft.quiet ? { quiet_start: draft.quiet_start, quiet_end: draft.quiet_end } : {}),
          } },
          schedule: { kind: "daily", timezone: draft.timezone, local_time: draft.clock },
          delivery: { web: draft.web, feishu: draft.feishu },
          model_profile_id: task?.model_profile_id ?? null,
          use_preferences: draft.activities && draft.usePreferences,
        };
        setReview({ spec, idempotency: task ? undefined : key() });
        window.requestAnimationFrame(() => preview.current?.focus());
      } catch (problem) { setError(String(problem)); }
      return;
    }
    saving.current = true;
    setBusy(true);
    try {
      const base = "/me/scheduled-tasks";
      onSaved(await client.write<ScheduledTask>(task ? base + "/" + pathId(task.id) : base,
        task ? "PATCH" : "POST", plan, review.idempotency));
    } catch (problem) { setError(String(problem)); }
    finally { saving.current = false; setBusy(false); }
  }

  return <Dialog title={task ? "编辑每日天气" : "设置每日天气"} className="dara-scheduled-dialog"
    close={() => { if (!saving.current) close(); }}>
    <form className="dara-scheduled-editor" onSubmit={submit}>
      <fieldset className="dara-scheduled-editor-fields" disabled={busy}>
        <p className="dara-scheduled-muted">每天把城市名发给 Open-Meteo 查询当地预报，在你选定的推送时区到点投递。</p>
        <div className="dara-scheduled-editor-group">
          <label className="dara-scheduled-control">城市<input required autoFocus value={draft.city} maxLength={40}
            placeholder="例如 北京" onChange={event => patch({ city: event.target.value })} /></label>
          <label className="dara-scheduled-control">名称<input value={draft.name} maxLength={120}
            placeholder="默认按城市命名" onChange={event => patch({ name: event.target.value })} /></label>
          <label className="dara-scheduled-control">每天投递时间<input type="time" required value={draft.clock}
            onChange={event => patch({ clock: event.target.value })} /></label>
          <label className="dara-scheduled-control">推送时区<select value={draft.timezone}
            onChange={event => patch({ timezone: event.target.value })}>
            {[...new Set([draft.timezone, ...zones])].map(zone => <option key={zone}>{zone}</option>)}
          </select></label>
        </div>
        <div className="dara-scheduled-editor-group">
          <div className="dara-scheduled-control"><span>接收方式</span><div className="dara-scheduled-checks">
            <label><input type="checkbox" checked={draft.web} onChange={event => patch({ web: event.target.checked })} />Dara 会话</label>
            <label><input type="checkbox" checked={draft.feishu} onChange={event => patch({ feishu: event.target.checked })} />本人飞书</label>
          </div></div>
          <label className="dara-scheduled-control">静默时段<input type="checkbox" checked={draft.quiet}
            onChange={event => patch({ quiet: event.target.checked })} /></label>
          {draft.quiet && <>
            <label className="dara-scheduled-control">静默开始<input required type="time" value={draft.quiet_start}
              onChange={event => patch({ quiet_start: event.target.value })} /></label>
            <label className="dara-scheduled-control">静默结束<input required type="time" value={draft.quiet_end}
              onChange={event => patch({ quiet_end: event.target.value })} /></label>
          </>}
          <label className="dara-scheduled-control">附带活动建议<input type="checkbox" checked={draft.activities}
            onChange={event => patch({ activities: event.target.checked, usePreferences: false })} /></label>
          {draft.activities && <label className="dara-scheduled-control">活动建议可使用已确认的天气偏好
            <input type="checkbox" checked={draft.usePreferences}
              onChange={event => patch({ usePreferences: event.target.checked })} /></label>}
        </div>
        {plan?.source.weather && <section className="dara-scheduled-preview" aria-label="每日天气预览">
          <h3 ref={preview} tabIndex={-1}>核对投递计划</h3>
          <strong>{plan.name}</strong>
          <p>每天 {plan.schedule.local_time} · {plan.schedule.timezone} · {[plan.delivery.web && "Dara 会话", plan.delivery.feishu && "本人飞书"].filter(Boolean).join("、")}</p>
          <p>{weatherScope(plan.source.weather, !!plan.use_preferences)}</p>
        </section>}
      </fieldset>
      {error && <p role="alert" className="dara-danger-text">{error}</p>}
      <footer className="dara-scheduled-actions">
        <button type="button" className="dara-secondary" onClick={close} disabled={busy}>取消</button>
        <button type="submit" className="dara-primary" disabled={busy}>
          {busy ? "正在保存…" : plan ? task ? "保存修改" : "确认创建" : "预览计划"}
        </button>
      </footer>
    </form>
  </Dialog>;
}
