import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { Dialog } from "./components";
import { convPath, key, pathId, type Flow, type HarnessClient, type Page, type Source } from "./harnessClient";
import { localFolderPreview, localFolderStatus, type LocalFolderPreview } from "./harnessLocalFolderTreeApi";
import { ChooseProjectMethod, SaveProjectMethod, type ProjectMethod } from "./HarnessProjectMethods";

type Columns = ProjectMethod["spec"]["columns"];
type Output = ProjectMethod["spec"]["output"];
type Role = keyof Columns;
type LocalTable = { path: string; local_version?: string; headers: string[]; size_bytes: number; format: string };
type Pending = { fingerprint: string; key: string; snapshot?: string };
type VerifiedMethod = {
  months: string[];
  inputs: { role: Role; month: string; source_id: string; name: string; revision: number }[];
  columns: Columns;
  policy: { sources: { relative_path: string; file_sha256: string }[] };
};
const roles = ["orders", "refunds"] as const;
const fields = ["key", "date", "amount"] as const;
const roleName: Record<Role, string> = { orders: "订单", refunds: "退款" };
const fieldName = { key: "订单关联键", date: "归属日期", amount: "金额" };
const defaultColumns: Columns = {
  orders: { key: "订单号", date: "下单日期", amount: "订单金额" },
  refunds: { key: "订单号", date: "退款入账日期", amount: "退款金额" },
};

type ReconciliationHandoff = { kind: "csv" | "policy"; path: string };

export function HarnessOrderRefundAnalysis({client, projectId, conversationId, connected, handoff}: {
  client: HarnessClient; projectId: string; conversationId: string; connected: boolean;
  handoff?: ReconciliationHandoff;
}) {
  const [available, setAvailable] = useState(false);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!connected) return;
    const abort = new AbortController();
    void localFolderStatus(client, projectId, abort.signal)
      .then(value => { if (!abort.signal.aborted) setAvailable(value.status === "available"); })
      .catch(() => { if (!abort.signal.aborted) setAvailable(false); });
    return () => abort.abort();
  }, [client, connected, projectId]);
  if (!available || !connected) return null;
  return <>
    <button type="button" className="dara-chip" onClick={() => setOpen(true)}>核对订单和退款</button>
    {open && <Dialog title="核对订单和退款" className="dara-harness-settings" close={() => setOpen(false)}>
      <ReconciliationForm client={client} projectId={projectId} conversationId={conversationId} handoff={handoff} />
    </Dialog>}
  </>;
}

function ReconciliationForm({client, projectId, conversationId, handoff}: {
  client: HarnessClient; projectId: string; conversationId: string;
  handoff?: ReconciliationHandoff;
}) {
  const project = "/projects/" + pathId(projectId);
  const workflows = convPath(conversationId) + "/data-workflows";
  const local = project + "/local-folder/order-refunds";
  const [sources, setSources] = useState<Source[]>([]);
  const [months, setMonths] = useState(["", ""]);
  const [choices, setChoices] = useState<Array<Source | undefined>>(Array.from({ length: 4 }));
  const [columns, setColumns] = useState<Columns>(defaultColumns);
  const [method, setMethod] = useState<string>();
  const [output, setOutput] = useState<Output>("summary");
  const [tablePath, setTablePath] = useState(handoff?.kind === "csv" ? handoff.path : "");
  const [table, setTable] = useState<{ data: LocalTable; key: string }>();
  const [policyPath, setPolicyPath] = useState(handoff?.kind === "policy" ? handoff.path : "");
  const [policy, setPolicy] = useState<LocalFolderPreview>();
  const [confirm, setConfirm] = useState(false);
  const [flow, setFlow] = useState<Flow>();
  const [proof, setProof] = useState<VerifiedMethod>();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const pending = useRef<Pending>(undefined);

  const refresh = useCallback(async (signal?: AbortSignal) => {
    const page = await client.get<Page<Source>>(project + "/sources", signal);
    if (!signal?.aborted) {
      setSources(page.items.filter(item => item.available && item.revision != null && (item.name || item.path).toLowerCase().endsWith(".csv")));
    }
  }, [client, project]);
  useEffect(() => {
    const abort = new AbortController();
    void refresh(abort.signal).catch(problem => { if (!abort.signal.aborted) setError(String(problem)); });
    return () => abort.abort();
  }, [refresh]);
  useEffect(() => {
    if (!flow?.id || ["succeeded", "failed", "cancelled"].includes(flow.phase)) return;
    const abort = new AbortController();
    const timer = window.setTimeout(() => {
      void client.get<Flow>(workflows + "/" + pathId(flow.id), abort.signal)
        .then(next => { if (!abort.signal.aborted) setFlow(next); })
        .catch(problem => { if (!abort.signal.aborted) setError(String(problem)); });
    }, 1250);
    return () => { window.clearTimeout(timer); abort.abort(); };
  }, [client, flow, workflows]);
  useEffect(() => {
    if (!flow?.id || flow.transform_status !== "succeeded") return;
    const abort = new AbortController();
    void client.get<VerifiedMethod>(workflows + "/" + pathId(flow.id) + "/method", abort.signal)
      .then(value => { if (!abort.signal.aborted) setProof(value); })
      .catch(() => { if (!abort.signal.aborted) setProof(undefined); });
    return () => abort.abort();
  }, [client, flow?.id, flow?.transform_status, workflows]);
  async function perform(work: () => Promise<void>) {
    setBusy(true);
    setError("");
    setMessage("");
    try { await work(); }
    catch (problem) { setError(problem instanceof Error ? problem.message : "暂未收到回执，可用原操作重试。"); }
    finally { setBusy(false); }
  }
  function verifyTable(event: FormEvent) {
    event.preventDefault();
    const path = tablePath.trim();
    setTable(undefined);
    void perform(async () => {
      const detail = await client.get<LocalTable>(
        project + "/local-folder/discovery/inspect?" + new URLSearchParams({ path }),
      );
      if (detail.path !== path || detail.format !== "csv" || !detail.local_version || detail.size_bytes > 4 * 1024 * 1024) {
        throw new Error("请选择可稳定读取且不超过 4 MiB 的 CSV。");
      }
      setTable({ data: detail, key: key() });
    });
  }
  function publish() {
    if (!table) return;
    void perform(async () => {
      const receipt = await client.write<{ source_id: string; revision: number }>(local + "/table", "POST",
        { path: table.data.path, version: table.data.local_version, confirm: true }, table.key);
      setTable(undefined);
      setTablePath("");
      setMessage("已发布所确认的 CSV，项目版本 " + receipt.revision + "。现在可以选入核算。");
      await refresh();
    });
  }
  function previewPolicy() {
    const path = policyPath.trim();
    setPolicy(undefined);
    setConfirm(false);
    void perform(async () => {
      const preview = await localFolderPreview(client, projectId, path, new AbortController().signal);
      if (preview.path !== path || preview.size_bytes > 24 * 1024) throw new Error("请选择不超过 24 KiB 的 TXT 或 Markdown 口径文件。");
      setPolicy(preview);
    });
  }
  function selectMethod(item?: ProjectMethod) {
    setMethod(item?.id);
    setConfirm(false);
    if (item) {
      setColumns(item.spec.columns);
      setOutput(item.spec.output);
    }
  }
  const ready = !busy && !flow && confirm && policy && months.every(Boolean) && months[0] !== months[1]
    && choices.every(item => item?.revision != null && Number.isSafeInteger(item.revision) && item.revision > 0)
    && new Set(choices.map(item => item?.id)).size === 4
    && roles.every(role => fields.every(field => columns[role][field].trim()));
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!ready || !policy) return;
    void perform(async () => {
      const inputs = choices.map((item, index) => ({
        source_id: item!.id, revision: item!.revision, role: roles[index % 2], month: months[Math.floor(index / 2)],
      }));
      const body = { months, inputs, columns, output, method_id: method, confirm: true };
      const fingerprint = JSON.stringify([body, policy.path, policy.version]);
      let operation = pending.current;
      if (!operation || operation.fingerprint !== fingerprint) pending.current = operation = { fingerprint, key: key() };
      if (!operation.snapshot) {
        const staged = await client.write<{ snapshot_id: string }>(local + "/policy", "POST", {
          conversation_id: conversationId, path: policy.path, version: policy.version, confirm: true,
        }, operation.key);
        operation.snapshot = staged.snapshot_id;
      }
      const accepted = await client.write<Flow>(workflows + "/order-refunds", "POST", {
        ...body, policy_snapshot_id: operation.snapshot,
      }, operation.key);
      setFlow(accepted);
      setPolicy(undefined);
    });
  }

  return <div className="dara-harness-settings-body">
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    {flow ? <>
      {flow.phase === "succeeded" ? <p role="status">核算已通过验证，结果在原会话。</p>
        : ["failed", "cancelled"].includes(flow.phase) ? <p role="alert">
          {flow.analysis_error?.message || flow.transform_error?.message || flow.error || "核算未完成。"}
        </p> : <p role="status">核算正在原会话运行。</p>}
      {flow.transform_status === "succeeded" && <SaveProjectMethod client={client}
        projectId={projectId} conversationId={conversationId} flowId={flow.id} />}
      {proof && <details>
        <summary>核对所用表、字段及口径版本</summary>
        <ul>{proof.inputs.map(item => <li key={item.source_id}>
          {item.month} · {roleName[item.role]} · {item.name} · 版本 {item.revision}
        </li>)}</ul>
        {roles.map(role => <p key={role}>{roleName[role]}字段{" "}
          {fields.map(field => fieldName[field] + " " + proof.columns[role][field]).join("、")}</p>)}
        {proof.policy.sources.map(item => <p key={item.relative_path}>
          口径 {item.relative_path} · <code title={item.file_sha256}>{item.file_sha256.slice(0, 12)}</code>
        </p>)}
      </details>}
    </> : <>
      <details open={handoff?.kind === "csv" || undefined}>
        <summary>从本机文件夹发布一张 CSV</summary>
        <p>确认后，项目服务会保存所选 CSV 的副本。</p>
        <form className="dara-dialog-form" onSubmit={verifyTable}>
          <label>CSV 相对路径 <input value={tablePath} maxLength={512} onChange={event => {
            setTablePath(event.target.value);
            setTable(undefined);
          }} /></label>
          <button className="dara-secondary" disabled={busy || !tablePath.trim()}>核对此表版本</button>
        </form>
        {table && <p>{table.data.path} · {table.data.headers.join("、")}{" "}
          <button type="button" className="dara-chip" disabled={busy} onClick={publish}>确认将此版本发布为项目源</button></p>}
      </details>
      <ChooseProjectMethod client={client} projectId={projectId} onSelect={selectMethod} />
      <form className="dara-dialog-form" onSubmit={submit}>
        <fieldset disabled={busy} onChange={() => setConfirm(false)}>
          <legend>月份和项目表</legend>
          {months.map((month, i) => <section key={i}>
            <label>{i ? "第二个月份" : "第一个月份"} <input type="month" value={month}
              onChange={event => setMonths(values => values.map((value, j) => j === i ? event.target.value : value))} /></label>
            {roles.map((role, r) => {
              const slot = 2 * i + r;
              return <label key={role}>{i ? "第二个月" : "第一个月"}{roleName[role]}表{" "}
                <select value={choices[slot]?.id ?? ""} onChange={event => {
                  const source = sources.find(item => item.id === event.target.value);
                  setChoices(values => values.map((value, j) => j === slot ? source : value));
                }}>
                  <option value="">请选择已发布项目表</option>
                  {sources.map(item => <option key={item.id} value={item.id}>{item.name || "项目 CSV"} · 版本 {item.revision}</option>)}
                </select>
                {choices[slot]?.revision != null && <span> 已选版本 {choices[slot].revision}</span>}
              </label>;
            })}
          </section>)}
        </fieldset>
        <fieldset disabled={busy || Boolean(method)}>
          <legend>确认字段映射</legend>
          {roles.map(role => fields.map(field => <label key={role + field}>{roleName[role]}{fieldName[field]}{" "}
            <input value={columns[role][field]} maxLength={96} onChange={event => {
              setColumns(value => ({ ...value, [role]: { ...value[role], [field]: event.target.value } }));
              setConfirm(false);
            }} />
          </label>))}
        </fieldset>
        <label>口径文件相对路径 <input value={policyPath} maxLength={512} disabled={busy}
          onChange={event => { setPolicyPath(event.target.value); setPolicy(undefined); setConfirm(false); }} /></label>
        <button type="button" className="dara-secondary" disabled={busy || !policyPath.trim()} onClick={previewPolicy}>预览口径原文</button>
        {policy && <pre>{policy.text}</pre>}
        <label>报告格式 <select value={output} disabled={busy} onChange={event => {
          setOutput(event.target.value === "table" ? "table" : "summary");
          setConfirm(false);
        }}><option value="summary">简洁说明</option><option value="table">按月明细表</option></select></label>
        <label><input type="checkbox" checked={confirm} disabled={busy || !policy} onChange={event => setConfirm(event.target.checked)} />
          确认用已列出的四个表版本及预览的口径文件提交核算</label>
        {policy && <p>口径原文将作为本次核算的受限快照。</p>}
        <button className="dara-primary" disabled={!ready}>提交到原会话</button>
      </form>
    </>}
  </div>;
}
