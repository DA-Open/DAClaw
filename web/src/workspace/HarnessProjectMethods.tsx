import { useEffect, useRef, useState } from "react";
import { key, pathId, type HarnessClient } from "./harnessClient";

type Columns = { key: string; date: string; amount: string };
type Output = "summary" | "table";

export type ProjectMethod = {
  id: string;
  project_id: string;
  name: string;
  spec: {
    recipe: "order_refunds.v1";
    columns: { orders: Columns; refunds: Columns };
    output: Output;
    formula: string;
    condition: string;
    verified_result_ref: string;
    verified_flow_id: string;
  };
};

const methods = (projectId: string) => "/projects/" + pathId(projectId) + "/methods";

function useMethods(client: HarnessClient, projectId: string, revision = 0) {
  const [result, setResult] = useState<{ client: HarnessClient; projectId: string; items: ProjectMethod[] }>();
  useEffect(() => {
    const abort = new AbortController();
    void client.get<{ items: ProjectMethod[] }>(methods(projectId), abort.signal).then(value => {
      if (!abort.signal.aborted) setResult({ client, projectId, items: value.items });
    }).catch(() => { if (!abort.signal.aborted) setResult(undefined); });
    return () => abort.abort();
  }, [client, projectId, revision]);
  return result?.client === client && result.projectId === projectId ? result.items : undefined;
}

export function SaveProjectMethod({ client, projectId, conversationId, flowId }: {
  client: HarnessClient; projectId: string; conversationId: string; flowId: string;
}) {
  const available = useMethods(client, projectId) !== undefined;
  const [editing, setEditing] = useState(false);
  const [name, setName] = useState("月度订单与退款净额");
  const [output, setOutput] = useState<Output>("summary");
  const [saved, setSaved] = useState(false);
  const [issue, setIssue] = useState("");
  const [busy, setBusy] = useState(false);
  const receipt = useRef<{ input: string; key: string }>(undefined);

  async function save() {
    if (busy) return;
    setBusy(true);
    setIssue("");
    const body = { name: name.trim(), conversation_id: conversationId, flow_id: flowId, output, confirm: true };
    const input = JSON.stringify(body);
    if (receipt.current?.input !== input) receipt.current = { input, key: key() };
    try {
      await client.write<ProjectMethod>(methods(projectId), "POST", body, receipt.current.key);
      setSaved(true);
    } catch (problem) {
      setIssue(problem instanceof Error ? problem.message : "暂未收到保存回执，可用原操作重试。");
    } finally {
      setBusy(false);
    }
  }

  if (!available) return null;
  if (saved) return <p role="status">已保存到项目方法。下次需重新确认月份、输入版本和口径。</p>;
  if (!editing) return <button type="button" className="dara-secondary" onClick={() => setEditing(true)}>保存到项目方法</button>;
  return <fieldset disabled={busy}>
    <legend>保存已核验的方法</legend>
    <label>方法名称 <input value={name} maxLength={100} onChange={event => setName(event.target.value)} /></label>
    <label>输出偏好 <select value={output} onChange={event => setOutput(event.target.value as Output)}>
      <option value="summary">文字摘要</option><option value="table">对照表</option>
    </select></label>
    <button type="button" className="dara-primary" disabled={!name.trim()} onClick={() => void save()}>确认保存方法</button>
    <button type="button" onClick={() => setEditing(false)}>取消</button>
    {issue && <p role="alert">{issue}</p>}
  </fieldset>;
}

export function ChooseProjectMethod({ client, projectId, onSelect }: {
  client: HarnessClient; projectId: string; onSelect: (item: ProjectMethod | undefined) => void;
}) {
  const [revision, setRevision] = useState(0);
  const list = useMethods(client, projectId, revision);
  const [selected, setSelected] = useState("");
  const [issue, setIssue] = useState("");
  const [busy, setBusy] = useState(false);
  const item = list?.find(candidate => candidate.id === selected);

  async function revoke() {
    if (!item || busy || !window.confirm("撤回此项目方法？以后提交新核算时将无法使用。")) return;
    setIssue("");
    setBusy(true);
    try {
      await client.write(methods(projectId) + "/" + pathId(item.id), "DELETE");
      setSelected("");
      onSelect(undefined);
      setRevision(value => value + 1);
    } catch (problem) {
      setIssue(problem instanceof Error ? problem.message : "暂未收到撤回回执。");
    } finally {
      setBusy(false);
    }
  }

  if (!list?.length && !issue) return null;
  return <section aria-label="项目方法">
    <label>复用已核验方法 <select value={item?.id ?? ""} disabled={busy} onChange={event => {
      const id = event.target.value;
      setSelected(id);
      onSelect(list?.find(candidate => candidate.id === id));
    }}>
      <option value="">本次重新设置</option>
      {list?.map(method => <option key={method.id} value={method.id}>{method.name}</option>)}
    </select></label>
    {item && <>
      <p>{item.spec.formula}。{item.spec.condition}</p>
      <p>输出偏好 {item.spec.output === "table" ? "对照表" : "文字摘要"}</p>
      <button type="button" className="dara-secondary" disabled={busy} onClick={() => void revoke()}>撤回方法</button>
    </>}
    {issue && <p role="alert">{issue}</p>}
  </section>;
}
