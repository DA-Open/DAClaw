import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { HarnessError, key, pathId, type HarnessClient } from "./harnessClient";
import type { LocalFolderPreview } from "./harnessLocalFolderTreeApi";
import { executeLocalWrite, localWriteReceipt, type LocalWriteReceipt } from "./harnessLocalFolderWriteApi";

type Choice = { id: string; title: string };
type Proposal = { proposal_id: string; conversation_id: string; reply_id: string };
type Review = {
  path: string; diff: string; expected_version: string; base_sha256: string; result_sha256: string;
  reply_id: string; snapshot_id: string; artifact_id: string;
  permit: string; operation_key: string; expires_at: number;
};

const base = (project: string) => "/projects/" + pathId(project) + "/local-folder/revisions";
const proposalPath = (project: string, proposal: Proposal) => base(project) + "/" + pathId(proposal.proposal_id);
const recent = (project: string) => "dara-local-revision:" + project;

function remembered(project: string): Proposal | undefined {
  try {
    const result = JSON.parse(sessionStorage.getItem(recent(project)) ?? "null") as Proposal | null;
    if (result && /^revision_[a-f0-9]{32}$/.test(result.proposal_id) &&
        /^conv_[a-f0-9]{32}$/.test(result.conversation_id) && /^msg_[a-f0-9]{32}:assistant$/.test(result.reply_id)) return result;
  } catch { /* The current view remains available without tab storage. */ }
}

function message(problem: unknown) {
  if (problem instanceof HarnessError) return problem.message;
  return "暂时无法核验建议，请重试当前操作。";
}

export function LocalFolderRevision({ client, project, file, onApplied }: {
  client: HarnessClient;
  project: string;
  file?: LocalFolderPreview;
  onApplied: (path: string) => void;
}) {
  const [capable, setCapable] = useState(0);
  const [choices, setChoices] = useState<Choice[]>();
  const [conversation, setConversation] = useState("");
  const [instruction, setInstruction] = useState("");
  const [proposedBase, setProposedBase] = useState<LocalFolderPreview>();
  const [proposal, setProposal] = useState(() => remembered(project));
  const [review, setReview] = useState<Review>();
  const [receipt, setReceipt] = useState<LocalWriteReceipt>();
  const [operationKey, setOperationKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [problem, setProblem] = useState("");
  const [undo, setUndo] = useState(false);
  const [undoKey, setUndoKey] = useState("");
  const creation = useRef<{ key: string; request: string }>(undefined);
  const pending = useRef<AbortController>(undefined);

  useEffect(() => {
    const abort = new AbortController();
    void client.get<{ available: boolean; max_bytes: number }>(base(project), abort.signal).then(result => {
      if (!abort.signal.aborted) setCapable(result.available ? result.max_bytes : 0);
    }).catch(() => undefined);
    return () => { abort.abort(); pending.current?.abort(); };
  }, [client, project]);

  async function run(work: (signal: AbortSignal) => Promise<void>) {
    if (pending.current) return;
    const abort = new AbortController();
    pending.current = abort;
    setBusy(true);
    setNotice("");
    setProblem("");
    try {
      await work(abort.signal);
    } catch (error) {
      if (!abort.signal.aborted) setProblem(message(error));
    } finally {
      if (!abort.signal.aborted) { pending.current = undefined; setBusy(false); }
    }
  }

  function remember(value?: Proposal) {
    setProposal(value);
    try {
      if (value) sessionStorage.setItem(recent(project), JSON.stringify(value));
      else sessionStorage.removeItem(recent(project));
    } catch { /* An explicit retry can still proceed in the current view. */ }
  }

  function upload(signal: AbortSignal) {
    if (!proposedBase || !conversation || !instruction.trim()) return Promise.resolve();
    const input = { conversation_id: conversation, instruction: instruction.trim(), path: proposedBase.path,
      expected_version: proposedBase.version, confirm: true };
    const request = JSON.stringify(input);
    if (creation.current?.request !== request) creation.current = { request, key: key() };
    return client.write<Proposal>(base(project), "POST", input, creation.current.key, signal).then(result => {
      if (signal.aborted) return;
      remember({ proposal_id: result.proposal_id, conversation_id: result.conversation_id, reply_id: result.reply_id });
      creation.current = undefined;
      setChoices(undefined);
      setProposedBase(undefined);
      setReview(undefined);
      setReceipt(undefined);
      setOperationKey("");
    });
  }

  function check(value: LocalWriteReceipt) {
    setReceipt(value);
    if (value.status === "applied" && value.path) {
      setReview(undefined);
      setNotice("已回读本机原文件：" + value.path);
      onApplied(value.path);
    } else if (value.status === "unknown") {
      setProblem("写入状态待核实。请查询同一操作。");
    } else {
      setProblem(value.reason === "authorization_required"
        ? "本机写权限或确认已失效。请刷新权限，重新核对差异。" : "未能核实写入，请检查原文件及建议。");
    }
  }

  async function apply(signal: AbortSignal) {
    if (!proposal || !review) return;
    setOperationKey(review.operation_key);
    try {
      const result = await client.write<LocalWriteReceipt>(
        proposalPath(project, proposal) + "/apply", "POST", { permit: review.permit, confirm: true },
        review.operation_key, signal,
      );
      if (!signal.aborted) check(result);
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof HarnessError && [400, 403, 404, 409].includes(error.status)) setOperationKey("");
      throw error;
    }
  }

  async function restore(signal: AbortSignal, lookup = false) {
    const operation = undoKey || key();
    setUndoKey(operation);
    const result = lookup
      ? await localWriteReceipt(client, project, operation, signal)
      : await executeLocalWrite(client, project, { kind: "undo", previous_id: operationKey }, operation, signal);
    if (signal.aborted) return;
    if (result.status === "applied" && result.path) {
      setOperationKey("");
      setReceipt(undefined);
      setUndo(false);
      setUndoKey("");
      setNotice("已恢复原文件：" + result.path);
      onApplied(result.path);
    } else {
      if (result.status !== "unknown") setUndoKey("");
      setProblem("未能确认撤销结果，请检查当前文件与权限。");
    }
  }

  if (!capable || (!proposal && !file && !proposedBase)) return null;
  return <section aria-label="Agent 原件建议" className="dara-local-editor">
    <div className="dara-harness-row dara-local-editor-actions">
      {file && file.size_bytes > 0 && file.size_bytes <= capable && !choices &&
        <button type="button" className="dara-secondary" disabled={busy} onClick={() => void run(async signal => {
          const result = await client.get<{ items: Choice[] }>("/conversations?project_id=" + pathId(project), signal);
          if (!signal.aborted) {
            setChoices(result.items);
            setConversation(result.items[0]?.id ?? "");
            setProposedBase(file);
          }
        })}>提出原件修改建议</button>}
      {proposal && <Link to={"/chat/" + pathId(proposal.conversation_id)}>查看原会话</Link>}
    </div>
    {choices && proposedBase && (choices.length ? <form className="dara-local-editor-confirm" onSubmit={event => {
      event.preventDefault();
      void run(upload);
    }}>
      <p>提交 {proposedBase.path} 的版本 {proposedBase.version.slice(0, 12)} 与修改要求。
        所选原会话会生成建议，此步骤不会改动本机文件。</p>
      <label>原项目会话<select value={conversation} onChange={event => setConversation(event.target.value)}>
        {choices.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
      </select></label>
      <label>修改要求<textarea required maxLength={1500} rows={3} value={instruction}
        onChange={event => setInstruction(event.target.value)} /></label>
      <div className="dara-harness-row dara-local-editor-actions">
        <button type="submit" className="dara-secondary" disabled={busy}>确认提交原稿快照</button>
        <button type="button" className="dara-secondary" disabled={busy}
          onClick={() => { setChoices(undefined); setProposedBase(undefined); }}>取消提交</button>
      </div>
    </form> : <p>请先在这个项目创建一条会话。</p>)}
    {proposal && !operationKey && <div className="dara-harness-row dara-local-editor-actions">
      <button type="button" className="dara-secondary" disabled={busy} onClick={() => void run(async signal => {
        try {
          const result = await client.get<Review>(proposalPath(project, proposal) + "/preview", signal);
          if (!signal.aborted) setReview(result);
        } catch (error) {
          if (error instanceof HarnessError && error.status === 404) setProblem("原会话暂没有可核验的建议，可打开查看进度。");
          else throw error;
        }
      })}>{review ? "刷新建议差异" : "核对建议差异"}</button>
      <button type="button" className="dara-secondary" disabled={busy} onClick={() => void run(async signal => {
        await client.write(proposalPath(project, proposal), "DELETE", undefined, undefined, signal);
        if (!signal.aborted) { remember(); setReview(undefined); setNotice("已拒绝建议，原件未改变。"); }
      })}>拒绝建议</button>
    </div>}
    {review && <section aria-label="建议差异" className="dara-local-editor-confirm">
      <p>{review.path} · 核对原件与建议差异，再确认写回。</p>
      <details><summary>建议来源与两个内容摘要</summary>
        <dl><dt>原任务回复</dt><dd>{review.reply_id}</dd><dt>核验产物</dt><dd>{review.artifact_id}</dd>
          <dt>输入快照</dt><dd>{review.snapshot_id}</dd><dt>原件</dt><dd>{review.base_sha256}</dd>
          <dt>建议</dt><dd>{review.result_sha256}</dd></dl>
      </details>
      <div className="dara-local-editor-diff"><div><pre>{review.diff}</pre></div></div>
      <p>确认有效至 {new Date(review.expires_at * 1000).toLocaleTimeString("zh-CN")}。</p>
      <button type="button" className="dara-secondary" disabled={busy || Boolean(operationKey)}
        onClick={() => void run(apply)}>确认写回原文件</button>
    </section>}
    {operationKey && (!receipt || receipt.status !== "applied") && <button type="button" className="dara-secondary"
      disabled={busy} onClick={() => void run(async signal => {
        const result = await localWriteReceipt(client, project, operationKey, signal);
        if (!signal.aborted) {
          if (result.reason === "operation_missing") { setOperationKey(""); setReview(undefined); }
          check(result);
        }
      })}>查询同一写入回执</button>}
    {receipt?.status === "applied" && operationKey && <div className="dara-harness-row dara-local-editor-actions">
      {undo ? <>
        {undoKey
          ? <button type="button" className="dara-secondary" disabled={busy}
            onClick={() => void run(signal => restore(signal, true))}>查询撤销回执</button>
          : <button type="button" className="dara-secondary" disabled={busy}
            onClick={() => void run(signal => restore(signal))}>确认撤销该建议</button>}
        <button type="button" className="dara-secondary" disabled={busy || Boolean(undoKey)}
          onClick={() => setUndo(false)}>取消撤销</button>
      </> : <button type="button" className="dara-secondary" disabled={busy} onClick={() => setUndo(true)}>撤销该建议</button>}
    </div>}
    {notice && <p role="status">{notice}</p>}
    {problem && <p role="alert">{problem}</p>}
  </section>;
}
