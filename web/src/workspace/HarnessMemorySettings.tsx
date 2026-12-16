import { useEffect, useId, useState } from "react";
import { Dialog } from "./components";
import { WeatherCitySettings } from "./HarnessPersonalAdvice";
import { SettingsGroup, SettingsRow } from "./HarnessSettingsLayout";
import { pathId } from "./harnessClient";
import type { HarnessClient, Memory } from "./harnessClient";
import "./harness-memory-settings.css";

type Kind = "preference" | "fact";
type MemorySummaryRecord = Memory & {
  kind?: Kind;
  pinned?: boolean;
  display_slot?: DisplaySlot;
  expires_at?: string | null;
  text: string | null;
  observations?: { origin: "current" | "earlier"; text: string }[];
};
type MemoryGroups = { candidates: MemorySummaryRecord[]; confirmed: MemorySummaryRecord[] };
const displaySlots = {
  "display.language": { label: "报告语言", values: { zh: "中文", en: "英文" } },
  "display.detail": { label: "报告详略", values: { brief: "简洁", standard: "标准", detailed: "详细" } },
  "display.presentation": { label: "报告呈现", values: { chart: "优先图表", table: "优先表格", chart_and_table: "图表与表格" } },
} as const;
type DisplaySlot = keyof typeof displaySlots;
type MemoryDetails = { text: string; record: { tags: string[]; expires_at?: string | null } };
type Editor = { id?: string; original?: MemoryDetails; kind: Kind; title: string; text: string;
  expires: string; pinned: boolean; slot: DisplaySlot | ""; displayValue: string };
function displaySlot(value: string): value is DisplaySlot {
  return Object.hasOwn(displaySlots, value);
}
function localInputDate(value?: string | null) {
  const date = value ? new Date(value) : undefined;
  if (!date || Number.isNaN(date.getTime())) return "";
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}
function newEditor(kind: Kind): Editor {
  return { kind, title: "", text: "", expires: "", pinned: false, slot: "", displayValue: "" };
}
type MemoryAction = "confirm" | "reject" | "forget";
const summaryPath = "/me/memory?include_text=true";

function dateText(value?: string) {
  if (!value) return undefined;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return undefined;
  return new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" }).format(date);
}

function updatedTime(value?: string) {
  const formatted = dateText(value);
  return formatted && <time className="dara-memory-time" dateTime={value}>{formatted}</time>;
}

export function HarnessMemorySettings({ client, enabled, busy, onToggle, personalAdvice }: {
  client: HarnessClient; enabled: boolean; busy: boolean; onToggle: () => void; personalAdvice?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [cityOpen, setCityOpen] = useState(false);

  return <>
    <SettingsGroup title="记忆偏好">
      <SettingsRow title="启用记忆"
        description="普通聊天和 Dara 会按话题参考相关的已确认记忆，数据报告采用已确认的展示偏好。定时简报需在对应任务里单独允许使用偏好。关闭后暂停使用，已保存的记忆仍保留。" controls={
        <button type="button" className="dara-settings-switch" role="switch" aria-checked={enabled}
          aria-label="启用记忆" disabled={busy} onClick={onToggle}><span /></button>
      } />
      <SettingsRow title="记忆摘要" description="可编辑或忘记单条记忆，也可以审核 Dara 提议的候选。"
        controls={<button type="button" className="dara-secondary" onClick={() => setOpen(true)}>打开记忆摘要</button>} />
    </SettingsGroup>
    {personalAdvice && <SettingsGroup title="天气">
      <SettingsRow title="常用天气城市" description="设置、修改或撤销用于公开天气查询的城市。"
        controls={<button type="button" className="dara-secondary" onClick={() => setCityOpen(true)}>管理天气城市</button>} />
    </SettingsGroup>}
    {cityOpen && personalAdvice && <WeatherCitySettings client={client} close={() => setCityOpen(false)} />}
    {open && <MemorySummary client={client} close={() => setOpen(false)} />}
  </>;
}

function MemorySummary({ client, close }: { client: HarnessClient; close: () => void }) {
  const preferenceHelpId = useId();
  const [memories, setMemories] = useState<MemoryGroups>();
  const [editor, setEditor] = useState<Editor>();
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    void client.get<MemoryGroups>(summaryPath, controller.signal).then(setMemories).catch(error => {
      if (!controller.signal.aborted) setError(String(error));
    });
    return () => controller.abort();
  }, [client]);

  async function refresh() {
    setMemories(await client.get<MemoryGroups>(summaryPath));
  }

  async function run(action: () => Promise<void>, success = "") {
    setBusy(true);
    setError("");
    setStatus("");
    try {
      await action();
      setStatus(success);
    } catch (error) {
      setError(String(error));
    } finally {
      setBusy(false);
    }
  }

  function action(memory: Memory, operation: MemoryAction, success: string) {
    void run(async () => {
      await client.write(`/memories/${pathId(memory.id)}/${operation}`, "POST");
      setEditor(undefined);
      await refresh();
    }, success);
  }

  function edit(memory: MemorySummaryRecord) {
    void run(async () => {
      const original = await client.get<MemoryDetails>("/memories/" + pathId(memory.id));
      const slots = original.record.tags.filter(displaySlot);
      const slot = memory.kind === "fact" ? "" : slots.length === 1 ? slots[0] : "";
      setEditor({ ...newEditor(memory.kind ?? "preference"), id: memory.id, original, title: memory.summary,
        text: slot ? "" : original.text, slot, displayValue: slot ? original.text.trim() : "",
        pinned: original.record.tags.includes("pinned"), expires: localInputDate(original.record.expires_at) });
    });
  }

  function secondary(label: string, click: () => void) {
    return <button type="button" className="dara-secondary" onClick={click} disabled={busy}>{label}</button>;
  }

  function body(memory: MemorySummaryRecord) {
    const expiry = dateText(memory.expires_at ?? undefined);
    const display = memory.display_slot && displaySlots[memory.display_slot];
    const bodyText = display && memory.text ? Object.entries(display.values).find(([key]) => key === memory.text?.trim())?.[1]
      : memory.text;
    return <>
      <p className="dara-settings-description dara-memory-record-meta">
        {display ? display.label : memory.kind === "fact" ? "个人事实" : "个人偏好"}
        {memory.pinned && " · 已置顶"}
        {expiry && <> · 到期于 <time dateTime={memory.expires_at ?? undefined}>{expiry}</time></>}
      </p>
      {bodyText !== memory.summary && <p className="dara-settings-memory-detail">{bodyText ?? memory.text ?? "正文暂不可用。"}</p>}
    </>;
  }

  function sources(memory: MemorySummaryRecord) {
    if (!memory.observations?.length) return null;
    return <details className="dara-memory-sources">
      <summary>来源观察（{memory.observations.length}）</summary>
      <ul>{memory.observations.map(({ origin, text }) => <li key={origin}>
        <span>{origin === "current" ? "本轮消息" : "较早消息"}</span><q>{text}</q>
      </li>)}</ul>
    </details>;
  }

  function form(pending = false) {
    if (!editor) return null;
    const fields = editor;
    const display = fields.slot ? displaySlots[fields.slot] : undefined;
    const preferenceHelp = fields.kind === "preference" && !display ? preferenceHelpId : undefined;
    const content = display ? fields.displayValue : fields.text.trim();
    return <form className="dara-dialog-form dara-settings-inline-editor" onSubmit={event => {
      event.preventDefault();
      const summary = fields.title.trim();
      if (!summary || !content) return;
      void run(async () => {
        const prior = fields.original?.record;
        let expires_at: string | null = prior?.expires_at ?? null;
        if (fields.expires !== localInputDate(expires_at)) {
          if (!fields.expires) expires_at = null;
          else {
            const selected = new Date(fields.expires);
            if (Number.isNaN(selected.getTime()) || localInputDate(selected.toISOString()) !== fields.expires) {
              throw new Error("请选择一个有效的本地到期时间。");
            }
            expires_at = selected.toISOString();
          }
        }
        const tags = (prior?.tags ?? []).filter(tag => tag !== "pinned" && !displaySlot(tag));
        if (fields.pinned) tags.push("pinned");
        if (fields.slot) tags.push(fields.slot);
        const record = { text: content, summary, tags, expires_at };
        if (fields.id) await client.write(`/memories/${pathId(fields.id)}/revise`, "POST", record);
        else await client.write("/memories", "POST", { kind: fields.kind, ...record });
        setEditor(undefined);
        await refresh();
      }, pending ? "候选已更新，仍待确认。" : "记忆已保存");
    }}>
      {fields.kind === "preference" && !pending && <label>偏好用途<select value={fields.slot} disabled={busy}
        onChange={event => {
          const slot = event.target.value;
          const selected = displaySlot(slot) ? slot : "";
          setEditor({ ...fields, slot: selected, displayValue: "",
            title: fields.title || (selected ? displaySlots[selected].label : "") });
        }}>
        <option value="">个人偏好</option>
        {Object.entries(displaySlots).map(([slot, item]) => <option key={slot} value={slot}>{item.label}</option>)}
      </select></label>}
      {preferenceHelp && <p className="dara-settings-description" id={preferenceHelp}>
        标题写清在什么情况下适用，正文写具体偏好、限制或取舍。有适用条件或例外，也请写进正文。
      </p>}
      <label>记忆标题<input value={fields.title} required maxLength={300} disabled={busy} aria-describedby={preferenceHelp}
        onChange={event => setEditor({ ...fields, title: event.target.value })} /></label>
      {display ? <label>{display.label}<select aria-label={display.label} value={fields.displayValue} required disabled={busy}
        onChange={event => setEditor({ ...fields, displayValue: event.target.value })}>
        <option value="">请选择</option>
        {Object.entries(display.values).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label> : <label>{fields.id ? "记忆正文" : fields.kind === "fact" ? "事实正文" : "偏好内容"}
        <textarea value={fields.text} required maxLength={4000} disabled={busy} aria-describedby={preferenceHelp}
          onChange={event => setEditor({ ...fields, text: event.target.value })} />
      </label>}
      <label>到期时间（可选，按本地时区）<input type="datetime-local" value={fields.expires} disabled={busy}
        onChange={event => setEditor({ ...fields, expires: event.target.value })} /></label>
      {!pending && <label className="dara-memory-pin"><input type="checkbox" checked={fields.pinned} disabled={busy}
        onChange={event => setEditor({ ...fields, pinned: event.target.checked })} />置顶这条记忆</label>}
      <div className="dara-settings-form-actions">
        <button className="dara-primary" disabled={busy || !fields.title.trim() || !content} type="submit">
          {pending ? "保存候选" : fields.id ? "保存记忆" : fields.kind === "fact" ? "保存事实" : "保存偏好"}
        </button>
        {secondary("取消", () => setEditor(undefined))}
      </div>
    </form>;
  }

  const lastUpdate = updatedTime(memories?.confirmed[0]?.updated_at);
  return <Dialog title="记忆摘要" className="dara-memory-summary" close={close}>
    <div className="dara-memory-content" aria-busy={busy}>
      {lastUpdate && <p className="dara-settings-description dara-memory-updated">已确认摘要更新于 {lastUpdate}</p>}
      {error && <p role="alert">{error} {!memories && secondary("重新读取", () => void run(refresh))}</p>}
      {status && <p className="dara-settings-description" role="status">{status}</p>}
      {!memories && !error && <p role="status">正在读取记忆…</p>}
      {memories && <>
        <SettingsGroup title="已确认的记忆">
          {memories.confirmed.map(memory => <SettingsRow key={memory.id} title={memory.summary}
            description={updatedTime(memory.updated_at)} controls={editor?.id !== memory.id && <>
              {secondary("编辑记忆", () => edit(memory))}
              {secondary("忘记记忆", () => {
                if (window.confirm("忘记这条记忆？")) action(memory, "forget", "记忆已移除");
              })}
            </>}>
            {editor?.id === memory.id ? form() : body(memory)}
            {sources(memory)}
          </SettingsRow>)}
          {!memories.confirmed.length && <p>暂无已确认的记忆。</p>}
          {!editor && <div className="dara-memory-add">
            {secondary("添加个人事实", () => setEditor(newEditor("fact")))}
            {secondary("添加个人偏好", () => setEditor(newEditor("preference")))}
          </div>}
          {editor && !editor.id && <div className="dara-memory-add">{form()}</div>}
        </SettingsGroup>
        <SettingsGroup title="待确认的记忆">
          {memories.candidates.length > 0 && <p>候选在确认前不会用于个性化，可以先编辑，再决定是否保留。</p>}
          {memories.candidates.map(memory => <SettingsRow key={memory.id} title={memory.summary}
            description={updatedTime(memory.updated_at)} controls={editor?.id !== memory.id && <>
              {secondary("编辑候选", () => edit(memory))}
              {secondary("确认记忆", () => action(memory, "confirm", "已加入记忆摘要"))}
              {secondary("拒绝记忆", () => action(memory, "reject", "候选已拒绝"))}
            </>}>
            {editor?.id === memory.id ? form(true) : body(memory)}
            {sources(memory)}
          </SettingsRow>)}
          {!memories.candidates.length && <p>暂无待确认的记忆。</p>}
        </SettingsGroup>
      </>}
    </div>
  </Dialog>;
}
