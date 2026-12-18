import { useEffect, useRef, useState } from "react";
import { Cpu, Plus } from "lucide-react";
import { Dialog } from "./components";
import { pathId, type HarnessClient } from "./harnessClient";
import "./harness-model-settings.css";

type ModelProfile = { id: string; name: string; base_url: string; model: string; api_key_mask: string };
type Profiles = { enabled: boolean; active_id: string | null; selection_required: boolean; items: ModelProfile[] };
type Panel = { kind: "add" } | { kind: "edit" | "delete"; profile: ModelProfile };
type ModelDraft = Pick<ModelProfile, "name" | "base_url" | "model"> & { api_key?: string };

const profilesPath = "/me/model/profiles";
const profilePath = (id: string) => profilesPath + "/" + pathId(id);

function destination(value: string) {
  return value.trim().replace(/\/+$/, "");
}

function describeError(problem: unknown, apiKey?: string) {
  const message = problem instanceof Error ? problem.message : "操作未完成，请重试。";
  return apiKey && message.includes(apiKey) ? "服务未能完成操作，请核对模型配置后再试。" : message;
}

function ModelEditor({ client, profile, active, busy, localMode, run, save, cancel }: {
  client: HarnessClient;
  profile?: ModelProfile;
  active: boolean;
  busy: boolean;
  localMode: boolean;
  run: (action: () => Promise<void>, success?: string, sensitive?: string) => Promise<void>;
  save: (body: ModelDraft) => Promise<void>;
  cancel: () => void;
}) {
  const [name, setName] = useState(profile?.name ?? "");
  const [url, setUrl] = useState(profile?.base_url ?? "");
  const [model, setModel] = useState(profile?.model ?? "");
  const [secret, setSecret] = useState("");
  const [available, setAvailable] = useState<string[]>();
  const baseUrl = destination(url);
  const apiKey = secret.trim() || undefined;
  const keyRequired = !profile || baseUrl !== destination(profile.base_url);
  const payload = { base_url: baseUrl, api_key: apiKey };
  const canDiscover = !!baseUrl && (!keyRequired || !!apiKey);
  const changed = !profile || !!apiKey || keyRequired || name.trim() !== profile.name || model.trim() !== profile.model;
  const canSave = canDiscover && changed && !!name.trim() && !!model.trim();

  return <form className="dara-dialog-form dara-model-editor" autoComplete="off" onSubmit={event => {
    event.preventDefault();
    if (busy || !canSave) return;
    void run(() => save({ ...payload, name: name.trim(), model: model.trim() }), "模型配置已保存。", apiKey);
  }}>
    {active && <p className="dara-settings-description">这条配置正在使用。保存后，后续对话将使用更新后的设置。</p>}
    <label>配置名称<input maxLength={80} value={name} required disabled={busy}
      onChange={event => setName(event.target.value)} placeholder="例如 工作模型" /></label>
    <label>模型服务 URL<input type="url" maxLength={512} value={url} required disabled={busy} spellCheck={false}
      onChange={event => { setUrl(event.target.value); setAvailable(undefined); }} placeholder="https://api.example.com/v1" /></label>
    <p className="dara-settings-description">{localMode
      ? "填写可从本机直连的公网 HTTPS（443 端口）基础 URL，服务需兼容 OpenAI Chat Completions。"
      : "填写兼容 OpenAI Chat Completions 的服务基础 URL。"}</p>
    {localMode && <p className="dara-settings-description">模型请求不使用系统代理，也不支持 localhost、回环地址或本机 API。</p>}
    <label>API 密钥<input type="password" autoComplete="new-password" maxLength={512} value={secret}
      required={keyRequired} disabled={busy} placeholder={keyRequired ? "输入此服务的 API 密钥" : "留空保留原密钥"}
      onChange={event => { setSecret(event.target.value); setAvailable(undefined); }} /></label>
    <p className="dara-settings-description">{profile && keyRequired ? "服务 URL 已更改，请输入新服务的密钥。"
      : profile ? "服务 URL 不变时，留空可继续使用该配置原有的密钥。" : "密钥由服务端保存，之后切换配置时可直接使用。"}</p>
    <label>模型名称（API ID）<input maxLength={200} value={model} required disabled={busy} spellCheck={false}
      onChange={event => setModel(event.target.value)} placeholder="填写服务商提供的模型 ID" /></label>
    <div className="dara-model-discovery">
      <button type="button" className="dara-secondary" disabled={busy || !canDiscover} onClick={() => {
        setAvailable(undefined);
        void run(async () => {
          const { items } = await client.write<{ items: string[] }>("/me/model/list", "POST", {
            ...payload, profile_id: profile?.id,
          });
          setAvailable(items);
        }, "", apiKey);
      }}>读取可用模型</button>
      {available && (available.length ? <label>选择服务商模型<select disabled={busy}
        value={available.includes(model) ? model : ""} onChange={event => {
          if (event.target.value) setModel(event.target.value);
        }}>
        <option value="">选择模型</option>{available.map(value => <option key={value} value={value}>{value}</option>)}
      </select></label> : <p role="status">服务商没有列出模型，可以手动填写模型 ID。</p>)}
    </div>
    <div className="dara-settings-form-actions">
      <button type="button" className="dara-secondary" disabled={busy} onClick={cancel}>取消</button>
      <button type="submit" className="dara-primary" disabled={busy || !canSave}>保存配置</button>
    </div>
  </form>;
}

export function HarnessModelSettings({ client, localMode = false }: { client: HarnessClient; localMode?: boolean }) {
  const [view, setView] = useState<Profiles>();
  const [reload, setReload] = useState(0);
  const [panel, setPanel] = useState<Panel>();
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [problem, setProblem] = useState("");
  const writing = useRef(false);

  useEffect(() => {
    const request = new AbortController();
    void client.get<Profiles>(profilesPath, request.signal).then(value => {
      if (!request.signal.aborted) setView(value);
    }).catch(error => {
      if (!request.signal.aborted) setProblem(describeError(error));
    });
    return () => request.abort();
  }, [client, reload]);

  function show(next?: Panel) {
    if (writing.current) return;
    setProblem("");
    setFeedback("");
    setPanel(next);
  }

  async function run(action: () => Promise<void>, success = "", sensitive?: string) {
    if (writing.current) return;
    writing.current = true;
    setBusy(true);
    setProblem("");
    setFeedback("");
    try {
      await action();
      setFeedback(success);
    } catch (error) {
      setProblem(describeError(error, sensitive));
    } finally {
      writing.current = false;
      setBusy(false);
    }
  }

  async function save(body: ModelDraft) {
    const existing = panel?.kind === "edit" ? panel.profile : undefined;
    if (existing) {
      const changes: Partial<ModelDraft> = {};
      if (body.name !== existing.name) changes.name = body.name;
      if (body.model !== existing.model) changes.model = body.model;
      // Keep a replacement credential paired with its explicit destination.
      if (body.api_key || body.base_url !== destination(existing.base_url)) changes.base_url = body.base_url;
      if (body.api_key) changes.api_key = body.api_key;
      setView(await client.write<Profiles>(profilePath(existing.id), "PATCH", changes));
    } else {
      setView(await client.write<Profiles>(profilesPath, "POST", body));
    }
    setPanel(undefined);
  }

  const notice = <>{problem && <p className="dara-model-problem" role="alert">{problem}</p>}
    {feedback && <p className="dara-settings-description" role="status">{feedback}</p>}</>;

  if (!view) return <>{problem ? <>{notice}<button type="button" className="dara-secondary" onClick={() => {
    setProblem("");
    setReload(value => value + 1);
  }}>重新读取模型设置</button></> : <p role="status">正在读取模型设置…</p>}</>;
  if (!view.enabled) return <p>当前部署未启用个人模型配置。</p>;

  return <div className="dara-model-settings">
    <div className="dara-model-list-heading">
      <h3>模型配置</h3>
      <button type="button" className="dara-secondary dara-model-add" disabled={busy} onClick={() => show({ kind: "add" })}>
        <Plus size={16} aria-hidden="true" />添加模型
      </button>
    </div>
    {view.selection_required && <p className="dara-model-attention" role="status">
      {localMode ? "当前没有启用的个人模型。添加服务地址和密钥后，可使用聊天和需要模型的数据任务。"
        : "当前没有启用的个人模型。启用一条配置后，可继续普通文本聊天和 Dara 对话。"}
    </p>}
    <ul className="dara-model-list" aria-label="已保存的模型配置">
      {view.items.map(profile => {
        const active = profile.id === view.active_id;
        const path = profilePath(profile.id);
        return <li key={profile.id}>
          <article className="dara-model-card" data-active={active} aria-label={profile.name}>
            <div className="dara-model-copy">
              <div className="dara-model-name"><Cpu size={16} aria-hidden="true" /><h4>{profile.name}</h4>
                {active && <span className="dara-model-active">使用中</span>}
              </div>
              <p className="dara-model-detail">{profile.model}</p>
              <p className="dara-model-detail">{profile.base_url}</p>
            </div>
            <div className="dara-model-actions">
              {!active && <button type="button" className="dara-secondary" disabled={busy} onClick={() => {
                void run(async () => setView(await client.write<Profiles>(path + "/activate", "POST")), "已启用「" + profile.name + "」。");
              }}>启用</button>}
              <button type="button" className="dara-secondary" disabled={busy} title="向该配置的服务发送一次测试请求"
                onClick={() => { void run(async () => { await client.write(path + "/check", "POST"); }, "「" + profile.name + "」连接验证成功。"); }}>测试</button>
              <button type="button" className="dara-secondary" disabled={busy} onClick={() => show({ kind: "edit", profile })}>编辑</button>
              <button type="button" className="dara-secondary" disabled={busy} onClick={() => show({ kind: "delete", profile })}>删除</button>
            </div>
          </article>
        </li>;
      })}
    </ul>
    {!view.items.length && <p className="dara-model-empty">还没有个人模型配置。第一条配置保存后即可使用。</p>}
    {!panel && notice}
    {panel && <Dialog className="dara-model-dialog" close={() => show()}
      title={panel.kind === "add" ? "添加模型配置" : panel.kind === "edit" ? "编辑模型配置" : "删除模型配置"}>
      {panel.kind === "delete" ? <div className="dara-dialog-form">
        <p>删除「{panel.profile.name}」及其保存的密钥？</p>
        {panel.profile.id === view.active_id && <p>{localMode
          ? "删除当前配置后，需要模型的聊天和数据任务须重新启用个人模型。"
          : "删除当前配置后，普通文本聊天和 Dara 对话需要重新启用个人模型。系统不会自动启用其他服务。"}</p>}
        <div className="dara-settings-form-actions">
          <button type="button" className="dara-secondary" disabled={busy} onClick={() => show()}>取消</button>
          <button type="button" className="dara-primary dara-confirm-delete" disabled={busy} onClick={() => {
            void run(async () => {
              setView(await client.write<Profiles>(profilePath(panel.profile.id), "DELETE"));
              setPanel(undefined);
            }, "模型配置已删除。");
          }}>确认删除</button>
        </div>
      </div> : <ModelEditor client={client} profile={panel.kind === "edit" ? panel.profile : undefined} localMode={localMode}
        active={panel.kind === "edit" && panel.profile.id === view.active_id} busy={busy} run={run} save={save} cancel={() => show()} />}
      {notice}
    </Dialog>}
  </div>;
}
