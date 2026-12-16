import { useEffect, useRef, useState } from "react";
import { Dialog } from "./components";
import { pathId, type HarnessClient } from "./harnessClient";
import { weatherCity } from "./harnessWeather";
import "./harness-personal-advice.css";

type CityRecord = { id: string; tags: string[]; source_ref: string; updated_at: string; expires_at?: string | null };
const title = "常用天气城市";

export function WeatherCitySettings({ client, close }: { client: HarnessClient; close: () => void }) {
  const [records, setRecords] = useState<CityRecord[]>();
  const [city, setCity] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const operation = useRef(false);
  const current = records?.[0];

  useEffect(() => {
    const abort = new AbortController();
    async function load() {
      try {
        const { items } = await client.get<{ items: CityRecord[] }>("/memories?kind=preference&status=confirmed", abort.signal);
        const cities = items.filter(item => item.tags.includes("weather.city") && item.source_ref.startsWith("user:"))
          .sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
        const detail = cities[0] && await client.get<{ text: string }>("/memories/" + pathId(cities[0].id), abort.signal);
        if (!abort.signal.aborted) { setCity(detail?.text ?? ""); setRecords(cities); }
      } catch (problem) {
        if (!abort.signal.aborted) setError(String(problem));
      }
    }
    void load();
    return () => abort.abort();
  }, [client, reload]);

  async function mutate(remove: boolean) {
    if (operation.current || !records) return;
    operation.current = true;
    setBusy(true);
    setError("");
    try {
      if (remove) {
        for (const record of records) await client.write("/memories/" + pathId(record.id) + "/forget", "POST");
      } else {
        const text = weatherCity(city);
        if (!confirmed) return;
        const input = { text, summary: title, tags: ["weather.city"] };
        if (current) await client.write("/memories/" + pathId(current.id) + "/revise", "POST", {
          ...input, tags: current.tags, expires_at: current.expires_at ?? null,
        });
        else await client.write("/memories", "POST", { ...input, kind: "preference" });
      }
      close();
    } catch (problem) {
      setError(String(problem));
      if (remove) { setRecords(undefined); setReload(value => value + 1); }
    } finally { operation.current = false; setBusy(false); }
  }

  return <Dialog title={title} className="dara-operation-dialog" close={() => { if (!operation.current) close(); }}>
    <form className="dara-dialog-form dara-personal-advice-form" onSubmit={event => { event.preventDefault(); void mutate(false); }}>
      <p>授权后，Dara 可以用你填写的城市名向 Open-Meteo 查询天气。聊天中查找预报和气象预警时，也可能按服务配置将城市名发给 FreeSerp 或 Tavily。无需设备定位。</p>
      {!records && !error && <p role="status">正在读取城市…</p>}
      <fieldset className="dara-scheduled-editor-fields" disabled={busy || !records}>
        <label>城市<input value={city} onChange={event => setCity(event.target.value)} required maxLength={40}
          placeholder="例如 北京" autoComplete="off" /></label>
        <label className="dara-advice-consent"><input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} />
          允许用这个城市名公开查询天气</label>
      </fieldset>
      {error && <p role="alert" className="dara-danger-text">{error}</p>}
      <footer className="dara-scheduled-actions">
        {error && !records && <button type="button" className="dara-secondary" onClick={() => {
          setError(""); setReload(value => value + 1);
        }}>重新读取</button>}
        {current && <button type="button" className="dara-secondary" disabled={busy}
          onClick={() => { if (window.confirm("撤销常用城市的天气查询授权？")) void mutate(true); }}>撤销授权</button>}
        <button type="button" className="dara-secondary" disabled={busy} onClick={close}>取消</button>
        <button type="submit" className="dara-primary" disabled={busy || !records || !confirmed || !city.trim()}>保存城市</button>
      </footer>
    </form>
  </Dialog>;
}

const advice = {
  context: { name: "当前主题", example: "例如：以后推荐展览优先考虑地铁可达的地点" },
  weather: { name: "天气活动", summary: "天气活动建议偏好", example: "以后别推荐洗车" },
  books: { name: "图书推荐", summary: "图书推荐偏好", example: "选书优先工程实践" },
} as const;

export function AdviceButton({ client }: { client: HarnessClient }) {
  const [open, setOpen] = useState(false);
  const [saved, setSaved] = useState(false);
  return <>
    <button type="button" className="dara-secondary" onClick={() => { setSaved(false); setOpen(true); }}>调整建议</button>
    {saved && <span role="status">已保存，可在记忆摘要中编辑或移除。</span>}
    {open && <AdviceEditor client={client} close={() => setOpen(false)} saved={() => { setOpen(false); setSaved(true); }} />}
  </>;
}

function AdviceEditor({ client, close, saved }: { client: HarnessClient; close: () => void; saved: () => void }) {
  const [kind, setKind] = useState<keyof typeof advice>("context");
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const operation = useRef(false);
  const config = advice[kind];
  return <Dialog title="调整以后的建议" className="dara-operation-dialog" close={() => { if (!operation.current) close(); }}>
    <form className="dara-dialog-form dara-personal-advice-form" onSubmit={async event => {
      event.preventDefault();
      if (!value.trim() || operation.current) return;
      operation.current = true;
      setBusy(true);
      setError("");
      try {
        const text = value.trim();
        const summary = kind === "context" ? text : advice[kind].summary;
        await client.write("/memories", "POST", { kind: "preference", text, summary, tags: ["advice." + kind] });
        saved();
      } catch (problem) { setError(String(problem)); }
      finally { operation.current = false; setBusy(false); }
    }}>
      <fieldset className="dara-scheduled-editor-fields" disabled={busy}>
        <label>适用范围<select value={kind} onChange={event => {
          const scope = event.target.value;
          setKind(scope === "weather" || scope === "books" ? scope : "context");
          setValue("");
        }}>
          {Object.entries(advice).map(([key, item]) => <option value={key} key={key}>{item.name}</option>)}
        </select></label>
        {kind !== "context" && <button type="button" className="dara-secondary" onClick={() => setValue(config.example)}>{config.example}</button>}
        <label>偏好<textarea aria-label="偏好" rows={3} value={value} required maxLength={300}
          placeholder={kind === "context" ? advice.context.example : undefined}
          onChange={event => setValue(event.target.value)} /></label>
      </fieldset>
      <p>保存后可用于以后的同类建议。只想调整这一次，可以直接回复原消息。</p>
      {error && <p role="alert" className="dara-danger-text">{error}</p>}
      <footer className="dara-scheduled-actions">
        <button type="button" className="dara-secondary" onClick={close} disabled={busy}>取消</button>
        <button type="submit" className="dara-primary" disabled={busy || !value.trim()}>确认保存偏好</button>
      </footer>
    </form>
  </Dialog>;
}
