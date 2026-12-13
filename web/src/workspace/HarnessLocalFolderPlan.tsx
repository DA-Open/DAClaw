import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { key, pathId, type HarnessClient } from "./harnessClient";
import type { LocalFolderPreview } from "./harnessLocalFolderTreeApi";

const route = (project: string) => "/projects/" + pathId(project) + "/local-folder/plans";

type Choice = { id: string; title: string };

export function LocalFolderPlan({ client, project, file }: {
  client: HarnessClient; project: string; file: LocalFolderPreview;
}) {
  const [available, setAvailable] = useState(false);
  const [choices, setChoices] = useState<Choice[]>();
  const [conversation, setConversation] = useState("");
  const [goal, setGoal] = useState("");
  const [when, setWhen] = useState("");
  const [issue, setIssue] = useState("");
  const [saved, setSaved] = useState("");
  const [busy, setBusy] = useState(false);
  const operation = useRef<{ id: string; input: string }>(undefined);
  const request = useRef<AbortController>(undefined);

  useEffect(() => {
    const abort = new AbortController();
    if (file.size_bytes && file.size_bytes <= 4096) {
      void client.get<{ available: boolean }>(route(project), abort.signal).then(value => {
        if (!abort.signal.aborted) setAvailable(value.available);
      }).catch(() => undefined);
    }
    return () => { abort.abort(); request.current?.abort(); };
  }, [client, project, file.size_bytes]);

  async function open() {
    const abort = new AbortController();
    request.current?.abort();
    request.current = abort;
    setIssue("");
    try {
      const data = await client.get<{ items: Choice[] }>("/conversations?project_id=" + pathId(project), abort.signal);
      if (!abort.signal.aborted) {
        setChoices(data.items);
        setConversation(data.items[0]?.id ?? "");
      }
    } catch (problem) {
      if (!abort.signal.aborted) setIssue(String(problem));
    }
  }

  async function save() {
    if (busy || !conversation || !goal.trim() || !when) return;
    const date = new Date(when);
    if (Number.isNaN(date.getTime())) { setIssue("请选择计划时间。"); return; }
    const body = { conversation_id: conversation, name: goal.trim().slice(0, 100), instruction: goal.trim(),
      path: file.path, version: file.version, at: date.toISOString(), confirm: true };
    const input = JSON.stringify(body);
    if (operation.current?.input !== input) operation.current = { id: key(), input };
    request.current?.abort();
    const abort = new AbortController();
    request.current = abort;
    setIssue("");
    setBusy(true);
    try {
      const result = await client.write<{ id: string }>(route(project), "POST", body, operation.current.id, abort.signal);
      if (!abort.signal.aborted) setSaved(result.id);
    } catch (problem) {
      if (!abort.signal.aborted) setIssue(problem instanceof Error ? problem.message : "暂未收到计划回执。");
    } finally {
      if (!abort.signal.aborted) setBusy(false);
    }
  }

  if (!available) return null;
  if (saved) return <p role="status">已安排当前文件。<Link to={"/scheduled?task=" + pathId(saved)}>查看计划</Link></p>;
  return <section aria-label="本机计划">
    {!choices && <button type="button" className="dara-secondary" onClick={() => void open()}>安排检查此文件</button>}
    {choices && (choices.length ? <form onSubmit={event => { event.preventDefault(); void save(); }}>
      <p>到期会在所选会话留题。届时需在这台设备再次确认读取同一版本。</p>
      <label>原项目会话 <select value={conversation} onChange={event => setConversation(event.target.value)}>
        {choices.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
      </select></label>
      <label>计划问题 <input required maxLength={1500} value={goal} onChange={event => setGoal(event.target.value)} /></label>
      <label>本机时间 <input required type="datetime-local" value={when} onChange={event => setWhen(event.target.value)} /></label>
      <button type="submit" disabled={busy}>确认安排当前版本</button>
      <button type="button" disabled={busy} onClick={() => setChoices(undefined)}>取消</button>
    </form> : <p>请先在此项目创建会话，再安排本机计划。</p>)}
    {issue && <p role="alert">{issue}</p>}
  </section>;
}
