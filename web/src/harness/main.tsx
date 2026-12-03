import { useEffect, useRef, useState, type FormEvent } from "react";
import { createRoot } from "react-dom/client";
import { Activity, Bell, Database, LogOut, Settings } from "lucide-react";
import { Button } from "@/components/ui/button";
import { clearIdentity, HarnessApi, identityKey, idempotencyKey, pendingSubmission, type Runtime, type Task } from "./harnessApi";
import "./workbench.css";

const SESSION = "daraos:harness:login";
const sessionPrefix = (runtime: Runtime) => "daraos:harness:" + JSON.stringify([runtime.scope_id, runtime.actor_id]);
const taskPath = (id: string) => "/tasks/" + encodeURIComponent(id);
const errorText = (error: unknown) => error instanceof Error ? error.message : String(error);
const time = (value: string | null) => value ? new Date(value).toLocaleString() : "—";
const stopped = (task: Task) => ["succeeded", "failed", "cancelled"].includes(task.status);
const taskState: Record<Task["status"], string> = {
  queued: "已排队", running: "执行中", cancelling: "正在取消", waiting: "等待处理",
  succeeded: "已完成", failed: "执行失败", cancelled: "已取消",
};
const acceptance = {
  "data_analysis@2": { required_artifacts: ["analysis"], checks: [
    { id: "artifact_readable" }, { id: "required_sections", sections: ["Question", "Answer", "Evidence"] }, { id: "query_evidence" },
  ] },
  "document_draft@3": { required_artifacts: ["draft"], checks: [{ id: "artifact_readable" }] },
  "feishu_message@1": { required_artifacts: ["receipt"], checks: [{ id: "artifact_readable" }, { id: "feishu_receipt" }] },
};
type Capability = keyof typeof acceptance;

function App() {
  const current = useRef<HarnessApi | null>(null);
  const [session, setSession] = useState<{ api: HarnessApi; identity: Runtime } | null>(null);
  const [token, setToken] = useState("");
  const [failure, setFailure] = useState("");
  const [connecting, setConnecting] = useState(false);

  async function connect(value: string) {
    current.current?.close();
    setSession(null);
    setFailure("");
    setConnecting(true);
    const api = new HarnessApi(value);
    current.current = api;
    const prior = JSON.parse(sessionStorage.getItem(SESSION) || "null") as { token: string; prefix: string } | null;
    try {
      const identity = await api.get<Runtime>("/runtime/status");
      if (api.signal.aborted) return;
      const prefix = sessionPrefix(identity);
      if (prior && prior.prefix !== prefix) clearIdentity(prior.prefix);
      sessionStorage.setItem(SESSION, JSON.stringify({ token: value, prefix }));
      setToken("");
      setSession({ api, identity });
    } catch (error) {
      if (!api.signal.aborted) {
        if (prior) clearIdentity(prior.prefix);
        sessionStorage.removeItem(SESSION);
        setFailure(errorText(error));
      }
    } finally {
      if (current.current === api) setConnecting(false);
    }
  }

  useEffect(() => {
    const prior = JSON.parse(sessionStorage.getItem(SESSION) || "null") as { token: string } | null;
    if (prior?.token) void connect(prior.token);
    return () => current.current?.close();
  }, []);

  function signOut() {
    current.current?.close();
    if (session) clearIdentity(sessionPrefix(session.identity));
    sessionStorage.removeItem(SESSION);
    setSession(null);
  }

  if (!session) return <main className="harness-login">
    <div className="harness-logo"><Activity size={26} /> DaraOS</div>
    <h1>登录工作台</h1>
    <form onSubmit={(event) => { event.preventDefault(); void connect(token.trim()); }}>
      <label>试用令牌<input required autoFocus type="password" autoComplete="off" value={token}
        onChange={(event) => setToken(event.target.value)} /></label>
      <Button type="submit" disabled={connecting} className="primary">{connecting ? "正在验证…" : "进入工作台"}</Button>
    </form>
    {failure && <p role="alert" className="failure">{failure}</p>}
  </main>;

  return <Workbench key={sessionPrefix(session.identity)} {...session} signOut={signOut} />;
}

function Workbench({ api, identity, signOut }: { api: HarnessApi; identity: Runtime; signOut: () => void }) {
  const [page, setPage] = useState("analysis");
  return <div className="harness-shell">
    <aside>
      <div className="harness-logo"><Activity size={23} /> DaraOS</div>
      <nav aria-label="工作台">
        {[{ id: "analysis", label: "分析任务", icon: Database }, { id: "inbox", label: "待看区", icon: Bell },
          { id: "subscriptions", label: "订阅与偏好", icon: Settings }].map(({ id, label, icon: Icon }) =>
          <button key={id} aria-current={page === id ? "page" : undefined} onClick={() => setPage(id)}>
            <Icon size={18} /> {label}
          </button>)}
      </nav>
      <div className="identity">
        <span title={identity.scope_id}>{identity.actor_id}</span>
        <Button variant="ghost" onClick={signOut}><LogOut size={16} /> 切换身份</Button>
      </div>
    </aside>
    <main className="workspace">
      {page === "analysis" && <Analysis api={api} prefix={sessionPrefix(identity)} />}
      {page === "inbox" && <Inbox api={api} />}
      {page === "subscriptions" && <Subscriptions api={api} />}
    </main>
  </div>;
}

function Analysis({ api, prefix }: { api: HarnessApi; prefix: string }) {
  const [id, setId] = useState(() => sessionStorage.getItem(identityKey(prefix)) || "");
  const [task, setTask] = useState<Task | null>(null);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [goal, setGoal] = useState("");
  const [file, setFile] = useState("");
  const [capability, setCapability] = useState<Capability>("data_analysis@2");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState("");
  const [approval, setApproval] = useState<{ id: string; args: string } | null>(null);
  const [upload, setUpload] = useState<File | null>(null);
  const [source, setSource] = useState("");
  const [uploadStatus, setUploadStatus] = useState("");
  const uploadRequest = useRef<{ source: string; file: File; key: string } | null>(null);
  const refresh = useRef<(() => void) | null>(null);

  useEffect(() => {
    if (!id) return;
    const controller = new AbortController();
    const signal = controller.signal;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const path = taskPath(id);
    const cursor = identityKey(prefix, id);
    async function getTask() {
      const snapshot = await api.get<Task>(path, signal);
      if (!signal.aborted) setTask((previous) => previous?.task_id === snapshot.task_id && previous.version > snapshot.version
        ? previous : snapshot);
      return snapshot;
    }
    refresh.current = () => { void getTask().catch((err) => { if (!signal.aborted) setError(errorText(err)); }); };

    async function monitor() {
      let done = false;
      try {
        await getTask();
        await api.events(id, sessionStorage.getItem(cursor), signal, (seq, payload) => {
          if (signal.aborted) return;
          setStatus(typeof payload.tool === "string" ? `${payload.tool} · ${payload.status}` : "");
          sessionStorage.setItem(cursor, seq);
          if (payload.type === "task_status_changed") refresh.current?.();
        });
        const latest = await getTask();
        done = stopped(latest);
        setStatus("");
        if (latest.result_ref && latest.status === "succeeded") {
          const body = await api.text(`/artifacts/${encodeURIComponent(latest.result_ref)}`, signal);
          if (!signal.aborted) setResult(body);
        }
      } catch (err) {
        if (!signal.aborted && !api.signal.aborted) setStatus(errorText(err));
      }
      if (!done && !signal.aborted && !api.signal.aborted) timer = setTimeout(monitor, 1500);
    }
    void monitor();
    return () => {
      controller.abort();
      clearTimeout(timer);
      refresh.current = null;
    };
  }, [api, id, prefix]);

  async function action(work: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try { await work(); } catch (err) { if (!api.signal.aborted) setError(errorText(err)); }
    finally { if (!api.signal.aborted) setBusy(false); }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const body = { goal: goal.trim(), capability_ref: capability, acceptance: acceptance[capability],
      input_refs: file.trim() ? [`file:${file.trim()}`] : [] };
    const pending = pendingSubmission(prefix, body);
    void action(async () => {
      const created = await api.send<{ task_id: string }>("/tasks", "POST", body, pending.key);
      if (api.signal.aborted) return;
      pending.clear();
      if (created.task_id !== id) {
        setTask(null);
        setResult("");
        setApproval(null);
        sessionStorage.setItem(identityKey(prefix), created.task_id);
        setId(created.task_id);
      }
    });
  }

  async function taskAction(path: string, body?: unknown) {
    await api.send(taskPath(id) + path, "POST", body);
    if (!api.signal.aborted) {
      setApproval(null);
      refresh.current?.();
    }
  }

  return <>
    <h1>分析任务</h1>
    <div className="harness-grid">
      <section className="panel">
        <h2>提交任务</h2>
        <form onSubmit={submit}>
          <label>任务类型<select value={capability} onChange={(event) => setCapability(event.target.value as Capability)}>
            <option value="data_analysis@2">数据分析</option><option value="document_draft@3">文档草稿</option>
            <option value="feishu_message@1">飞书消息</option>
          </select></label>
          <label>问题或目标<textarea required value={goal} onChange={(event) => setGoal(event.target.value)}
            placeholder="例如，对比各地区本月销售额并说明差异" /></label>
          <label>数据或材料路径<input value={file} onChange={(event) => setFile(event.target.value)} placeholder="服务器上的授权路径" /></label>
          <Button className="primary" disabled={busy || !goal.trim()}>提交任务</Button>
        </form>
      </section>
      <section className="panel" aria-live="polite">
        <h2>执行状态</h2>
        {!id && <p className="muted">提交后可查看进度、处理审批和读取结果。</p>}
        {id && <div className="row"><strong>{task ? taskState[task.status] : "正在恢复任务"}</strong>
          {task && !stopped(task) && <Button variant="outline" disabled={busy}
            onClick={() => void action(() => taskAction("/cancel"))}>取消任务</Button>}</div>}
        {status && <p className="muted">{status}</p>}
        {task?.error && <p className="failure">{task.error.message}</p>}
        {task?.wait_condition === "approval" && task.pending_approvals?.map((entry) => <div className="action-box" key={entry.action_id}>
          <strong>等待审批 · {entry.tool}</strong>
          {approval?.id !== entry.action_id ? <Button variant="outline" disabled={busy}
            onClick={() => void action(async () => {
              const args = await api.text(`/artifacts/${encodeURIComponent(entry.args_ref)}`);
              setApproval({ id: entry.action_id, args });
            })}>查看待审批内容</Button> : <>
            <pre>{approval.args}</pre>
            <div className="row">{(["approve", "reject"] as const).map((decision) => <Button key={decision}
              disabled={busy} variant="outline" onClick={() => void action(() => taskAction(
                `/approvals/${encodeURIComponent(entry.action_id)}`, { decision, request_hash: entry.request_hash }))}>
              {decision === "approve" ? "批准执行" : "拒绝"}</Button>)}</div>
          </>}
        </div>)}
        {task?.wait_condition === "input" && <form onSubmit={(event) => {
          event.preventDefault();
          void action(() => taskAction("/resume", { expected_version: task.version, input_refs: [`file:${file.trim()}`] }));
        }}>
          <p>任务等待补充输入。填写授权材料路径后继续。</p>
          <Button className="primary" disabled={!file.trim() || busy}>补充材料并继续</Button>
        </form>}
        {task?.unsettled_actions?.map((entry) => <div className="action-box" key={entry.action_id}>
          <strong>执行结果待确认 · {entry.tool}</strong>
          {entry.needs_manual_confirmation && <div className="row">{(["happened", "not_happened"] as const).map((outcome) =>
            <Button key={outcome} variant="outline" disabled={busy} onClick={() => void action(() => taskAction(
              `/actions/${encodeURIComponent(entry.action_id)}/resolve`, { outcome }))}>
              {outcome === "happened" ? "已发生" : "未发生"}</Button>)}</div>}
        </div>)}
        {result && <pre className="result">{result}</pre>}
      </section>
      <section className="panel">
        <h2>更新监测数据</h2>
        <form onSubmit={(event) => {
          event.preventDefault();
          if (!upload) return;
          if (!uploadRequest.current || uploadRequest.current.file !== upload || uploadRequest.current.source !== source) {
            uploadRequest.current = { source, file: upload, key: idempotencyKey() };
          }
          const request = uploadRequest.current;
          void action(async () => {
            const version = await api.upload(request.source.trim(), request.file, request.key);
            setFile(version.version_path);
            setUploadStatus(`已登记版本 ${version.revision}，版本文件已填入分析路径。`);
            uploadRequest.current = null;
          });
        }}>
          <label>订阅的数据源路径<input required value={source} onChange={(event) => setSource(event.target.value)} /></label>
          <label>新版文件<input required type="file" accept=".csv,.tsv,.parquet,.duckdb,.ddb"
            onChange={(event) => setUpload(event.target.files?.[0] ?? null)} /></label>
          <Button variant="outline" disabled={busy || !source.trim() || !upload}>登记并触发检查</Button>
        </form>
        {uploadStatus && <p role="status" className="muted">{uploadStatus}</p>}
      </section>
    </div>
    {error && <p role="alert" className="failure">{error}</p>}
  </>;
}

type InboxItem = { id: string; topic: string; status: string; created_at: string; suppressed_by?: string };
type InboxResult = { decision?: { draft?: { title: string; body: string }; rationale: string }; card?: unknown };

function Inbox({ api }: { api: HarnessApi }) {
  const [items, setItems] = useState<InboxItem[] | null>(null);
  const [expanded, setExpanded] = useState<{ id: string; text: string } | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function reload() { setItems(await api.get<InboxItem[]>("/inbox")); }
  async function run(work: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try { await work(); } catch (err) { if (!api.signal.aborted) setError(errorText(err)); }
    finally { if (!api.signal.aborted) setBusy(false); }
  }
  useEffect(() => { void reload().catch((err) => { if (!api.signal.aborted) setError(errorText(err)); }); }, [api]);

  const feedback = (item: InboxItem, ack: { status: "read" | "handled" | "ignored" }
    | { label: "useful" | "not_useful" | "harmful" }) =>
    api.send(`/inbox/${encodeURIComponent(item.id)}/ack`, "POST", ack);

  return <>
    <header className="row"><h1>待看区</h1><Button variant="outline" disabled={busy} onClick={() => void run(reload)}>刷新</Button></header>
    {!items && !error && <p>正在加载…</p>}
    {items?.length === 0 && <section className="panel muted">暂无待看事项。</section>}
    {items?.map((item) => <section className="panel inbox-item" key={item.id}>
      <div className="row"><h2>{item.topic}</h2><span className="muted">{time(item.created_at)}</span></div>
      {item.suppressed_by === "quiet_hours" && <p className="muted">产生于免打扰时段</p>}
      {expanded?.id === item.id && <pre>{expanded.text}</pre>}
      <div className="row actions">
        <Button variant="outline" disabled={busy} onClick={() => void run(async () => {
          const result = await api.get<InboxResult>(`/inbox/${encodeURIComponent(item.id)}/result`);
          setExpanded({ id: item.id, text: result.decision?.draft?.body || result.decision?.rationale
            || JSON.stringify(result.card, null, 2) });
          if (item.status === "pending") await feedback(item, { status: "read" });
          await reload();
        })}>查看详情</Button>
        {["pending", "read"].includes(item.status) && <>
          <Button variant="outline" disabled={busy} onClick={() => void run(async () => { await feedback(item, { status: "handled" }); await reload(); })}>标记已处理</Button>
          <Button variant="outline" disabled={busy} onClick={() => void run(async () => { await feedback(item, { status: "ignored" }); await reload(); })}>忽略</Button>
        </>}
        {(["useful", "not_useful", "harmful"] as const).map((label, index) => <Button key={label} variant="ghost" disabled={busy}
          onClick={() => void run(async () => { await feedback(item, { label }); await reload(); })}>
          {["有帮助", "无帮助", "有负面影响"][index]}</Button>)}
      </div>
      <p className="muted">{({ pending: "未读", read: "已读", handled: "已处理", ignored: "已忽略" })[item.status]}</p>
    </section>)}
    {error && <p role="alert" className="failure">{error}</p>}
  </>;
}

type Preference = { quiet_hours: [number, number]; proactivity: string; delivery_mode: string };
type Subscription = Preference & { id: string; goal: string; subject_ref: string; status: string };
type Baseline = { id: string; version: number; summary: string; subject_ref: string };
type BaselineBody = { sources: { path: string }[]; queries: { columns: string[]; row_count: number }[] };
const subscriptionState: Record<string, string> = {
  not_due: "未到检查时间或等待更新", silent: "无变化或静默", paused: "已暂停或额度不足",
  failed: "执行失败", checking: "正在检查", result_ready: "有待看结果", revoked: "已撤销",
};

function Subscriptions({ api }: { api: HarnessApi }) {
  const [runtime, setRuntime] = useState<Runtime | null>(null);
  const [subscriptions, setSubscriptions] = useState<Subscription[]>([]);
  const [baselines, setBaselines] = useState<Baseline[]>([]);
  const [baseline, setBaseline] = useState<BaselineBody | null>(null);
  const [memoryId, setMemoryId] = useState("");
  const [query, setQuery] = useState(0);
  const [column, setColumn] = useState("");
  const [goal, setGoal] = useState("");
  const [threshold, setThreshold] = useState("5");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function reload() {
    const [status, subs, memory] = await Promise.all([
      api.get<Runtime>("/runtime/status"), api.get<Subscription[]>("/subscriptions"),
      api.get<{ items: Baseline[] }>("/memories?kind=analysis"),
    ]);
    setRuntime(status); setSubscriptions(subs); setBaselines(memory.items);
  }
  async function run(work: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try { await work(); } catch (err) { if (!api.signal.aborted) setError(errorText(err)); }
    finally { if (!api.signal.aborted) setBusy(false); }
  }
  useEffect(() => { void reload().catch((err) => { if (!api.signal.aborted) setError(errorText(err)); }); }, [api]);
  const valid = baseline?.queries[query]?.row_count === 1 && column;

  return <>
    <header className="row"><h1>订阅与偏好</h1><Button variant="outline" disabled={busy} onClick={() => void run(reload)}>刷新</Button></header>
    {runtime && <section className="panel">
      <div className="row"><h2>运行状态</h2>
        <Button variant="outline" disabled={busy} onClick={() => void run(async () => {
          await api.send("/runtime/pause", "PUT", { paused: !runtime.scope_paused }); await reload();
        })}>{runtime.scope_paused ? "恢复当前用户" : "暂停当前用户"}</Button></div>
      <p className="muted">Scheduler {runtime.scheduler?.error || time(runtime.scheduler?.at ?? null)}
        {runtime.disk_free_bytes !== null && ` · 磁盘剩余 ${(runtime.disk_free_bytes / 1024 ** 3).toFixed(1)} GiB`}
        {runtime.global_paused && " · 服务已全局暂停"}</p>
    </section>}
    <div className="harness-grid">
      <section className="panel">
        <h2>创建分析监测</h2>
        <form onSubmit={(event) => {
          event.preventDefault();
          const item = baselines.find((entry) => entry.id === memoryId);
          if (!item || !baseline || !valid) return;
          void run(async () => {
            await api.send("/subscriptions", "POST", {
              goal, subject_ref: baseline.sources[0].path, resources: baseline.sources.map((entry) => entry.path),
              event_filter: { kind: "source_changed" }, capability_ref: "analysis_watch@1",
              baseline_ref: `memory:${item.id}@${item.version}`,
              watch: { query_index: query, column, min_relative_change: Number(threshold) / 100 },
            });
            setGoal(""); await reload();
          });
        }}>
          <label>分析基线<select value={memoryId} disabled={busy} onChange={(event) => {
            const id = event.target.value;
            setMemoryId(id); setBaseline(null); setColumn(""); setQuery(0);
            if (id) void run(async () => {
              const result = await api.get<{ text: string }>(`/memories/${encodeURIComponent(id)}`);
              const body = JSON.parse(result.text) as BaselineBody;
              setBaseline(body);
              const first = body.queries.findIndex((entry) => entry.row_count === 1);
              if (first >= 0) { setQuery(first); setColumn(body.queries[first].columns[0] ?? ""); }
            });
          }}><option value="">选择已核验的分析</option>{baselines.map((entry) =>
            <option key={entry.id} value={entry.id}>{entry.summary}</option>)}</select></label>
          {baselines.length === 0 && <p className="muted">完成一项有查询证据的数据分析后，可从结果创建监测。</p>}
          {baseline && <>
            <label>查询<select value={query} onChange={(event) => {
              const index = Number(event.target.value); setQuery(index); setColumn(baseline.queries[index].columns[0] ?? "");
            }}>{baseline.queries.map((entry, index) =>
              <option value={index} disabled={entry.row_count !== 1} key={index}>查询 {index + 1} · {entry.columns.join(", ")}</option>)}</select></label>
            <label>监测列<select value={column} onChange={(event) => setColumn(event.target.value)}>
              {baseline.queries[query]?.columns.map((name) => <option key={name}>{name}</option>)}</select></label>
          </>}
          <label>变化阈值（%）<input type="number" min="0.01" step="0.01" required value={threshold}
            onChange={(event) => setThreshold(event.target.value)} /></label>
          <label>监测目标<input required value={goal} onChange={(event) => setGoal(event.target.value)} /></label>
          <Button className="primary" disabled={busy || !valid || !goal.trim()}>创建监测</Button>
        </form>
      </section>
      <div>
        {subscriptions.map((sub) => {
          const data = runtime?.subscriptions.find((entry) => entry.id === sub.id);
          const path = `/subscriptions/${encodeURIComponent(sub.id)}`;
          return <section className="panel inbox-item" key={sub.id}>
            <h2>{sub.goal}</h2><p className="muted source">{sub.subject_ref}</p>
            {data && <p>{subscriptionState[data.state]} · 最近检查 {time(data.last_check)}</p>}
            {data?.reason && ["failed", "paused"].includes(data.state) && <p className="muted">{data.reason}</p>}
            {sub.status !== "revoked" && <>
              <PreferenceForm key={JSON.stringify([sub.id, sub.quiet_hours, sub.proactivity, sub.delivery_mode])}
                sub={sub} busy={busy} save={(body) => void run(async () => { await api.send(path, "PATCH", body); await reload(); })} />
              <div className="row actions">
                <Button variant="outline" disabled={busy} onClick={() => void run(async () => {
                  await api.send(path + "/pause", "PUT", { paused: !data?.paused }); await reload();
                })}>{data?.paused ? "恢复订阅" : "暂停订阅"}</Button>
                <Button variant="ghost" disabled={busy} onClick={() => {
                  if (window.confirm("撤销后将无法读取该订阅的历史结果。确定撤销？")) {
                    void run(async () => { await api.send(path, "DELETE"); await reload(); });
                  }
                }}>撤销订阅</Button>
              </div>
            </>}
          </section>;
        })}
      </div>
    </div>
    {error && <p role="alert" className="failure">{error}</p>}
  </>;
}

function PreferenceForm({ sub, save, busy }: { sub: Subscription; save: (value: Preference) => void; busy: boolean }) {
  const [start, setStart] = useState(sub.quiet_hours[0]);
  const [end, setEnd] = useState(sub.quiet_hours[1]);
  const [mode, setMode] = useState(sub.delivery_mode);
  const [level, setLevel] = useState(sub.proactivity);
  return <form className="preferences" onSubmit={(event) => {
    event.preventDefault(); save({ quiet_hours: [start, end], delivery_mode: mode, proactivity: level });
  }}>
    <div className="harness-grid">
      <label>免打扰开始（UTC）<input required type="number" min="0" max="23" value={start}
        onChange={(event) => setStart(event.target.valueAsNumber)} /></label>
      <label>免打扰结束（UTC）<input required type="number" min="0" max="23" value={end}
        onChange={(event) => setEnd(event.target.valueAsNumber)} /></label>
      <label>通知方式<select value={mode} onChange={(event) => setMode(event.target.value)}>
        <option value="digest">待看汇总</option><option value="notify">主动提示</option><option value="silent">静默</option>
      </select></label>
      <label>主动程度<select value={level} onChange={(event) => setLevel(event.target.value)}>
        <option value="quiet">少打扰</option><option value="normal">默认</option><option value="eager">积极提醒</option>
      </select></label>
    </div>
    <Button variant="outline" disabled={busy}>保存偏好</Button>
  </form>;
}

createRoot(document.getElementById("root")!).render(<App />);
