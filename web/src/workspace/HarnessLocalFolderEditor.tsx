import { useCallback, useEffect, useRef, useState } from "react";
import { HarnessError, key, type HarnessClient } from "./harnessClient";
import type { LocalFolderPreview } from "./harnessLocalFolderTreeApi";
import {
  changeLocalWritePermission, executeLocalWrite, localWritePermission, localWriteReceipt,
  type LocalWriteIntent, type LocalWritePermission, type LocalWriteReceipt,
} from "./harnessLocalFolderWriteApi";
import { useLocalWriteLease } from "./useLocalWriteLease";
import "./harness-local-folder-editor.css";

type Draft = {
  source?: LocalFolderPreview;
  kind: "text" | "directory";
  text: string;
  name: string;
  alternate: boolean;
};

type Proposal = { intent: LocalWriteIntent; label: string };
type Operation = Proposal & { id: string };

const newline = /\r\n|\r|\n/g;
const encode = new TextEncoder();

function plainText(text: string) {
  return text.replace(newline, "\n");
}

function lineEnding(text: string) {
  const endings = new Set(text.match(newline));
  return endings.size > 1 ? null : endings.values().next().value ?? "\r\n";
}

function serialize(text: string, base?: LocalFolderPreview) {
  const ending = base ? lineEnding(base.text) : "\r\n";
  if (ending === null) return null;
  const bom = base && base.size_bytes === encode.encode(base.text).length + 3;
  return (bom ? "\uFEFF" : "") + plainText(text).replaceAll("\n", ending);
}

function errorText(problem: unknown) {
  return problem instanceof HarnessError ? problem.message : "暂时无法核验本机写入，请重试。";
}

function outcomeText(receipt: LocalWriteReceipt) {
  if (receipt.status === "unknown") return "操作结果待核实。请查回原操作，避免重复提交。";
  if (receipt.reason === "target_exists") return "该名称已被占用，没有覆盖。";
  if (receipt.reason === "source_changed") return "原文件已变化，请对照磁盘与草稿、重载或另存。";
  if (receipt.reason === "file_in_use") return "文件正被其他程序占用，请在释放后重新核对。";
  if (receipt.reason === "no_space") return "本机可用空间不足。";
  if (receipt.reason === "operation_missing") return "暂未找到这条操作记录。";
  if (receipt.reason === "private_state_requires_same_volume") return "原件写入要求项目文件夹与本机私有操作目录位于同一磁盘卷。当前文件仍可预览。";
  if (receipt.reason === "private_state_unavailable") return "此卷无法保留私有的操作记录。请核对本机 NTFS 磁盘权限。当前文件仍可预览。";
  if (receipt.reason === "unsupported_volume") return "原件写入需要本机 NTFS 磁盘。";
  if (receipt.reason === "unsupported_file_metadata") return "无法安全保留此文件的 Windows 属性、权限或附加数据。原件保持只读，可另存为新的文本文件。";
  if (receipt.reason === "authorization_required") return "本机写权限已变化，请重新核对授权。";
  return "操作未完成。请检查本机文件状态。";
}

export function HarnessLocalFolderEditor({
  client, projectId, directory, preview, selectedFile, checkingPreview, onApplied, copyText, onWritableChange,
}: {
  client: HarnessClient;
  projectId: string;
  directory: string;
  preview?: LocalFolderPreview;
  selectedFile?: string;
  checkingPreview: boolean;
  onApplied?: (intent: LocalWriteIntent, receipt: LocalWriteReceipt) => void;
  copyText?: string;
  onWritableChange?: (writable: boolean) => void;
}) {
  const [permission, setPermission] = useState<LocalWritePermission>();
  const [permissionFailed, setPermissionFailed] = useState(false);
  const [enablePrompt, setEnablePrompt] = useState(false);
  const copying = copyText !== undefined;
  const [draft, setDraft] = useState<Draft | undefined>(() => copying
    ? { kind: "text", name: "", text: copyText, alternate: true } : undefined);
  const [proposal, setProposal] = useState<Proposal>();
  const [last, setLast] = useState<{ operation: Operation; receipt?: LocalWriteReceipt }>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const permissionRequest = useRef<AbortController>(undefined);
  const action = useRef<AbortController>(undefined);

  const refreshPermission = useCallback(async () => {
    permissionRequest.current?.abort();
    const request = new AbortController();
    permissionRequest.current = request;
    try {
      const result = await localWritePermission(client, projectId, request.signal);
      if (!request.signal.aborted) {
        setPermission(result);
        setPermissionFailed(false);
      }
    } catch {
      if (!request.signal.aborted) {
        setPermission(undefined);
        setPermissionFailed(true);
      }
    }
  }, [client, projectId]);

  useEffect(() => {
    const refresh = () => void refreshPermission();
    refresh();
    window.addEventListener("focus", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      permissionRequest.current?.abort();
      action.current?.abort();
    };
  }, [refreshPermission]);

  const writable = useLocalWriteLease(permission);
  useEffect(() => {
    onWritableChange?.(writable);
    return () => onWritableChange?.(false);
  }, [onWritableChange, writable]);
  const source = draft?.source;
  const selected = source && preview?.path === source.path ? preview : undefined;
  const conflict = source && !checkingPreview && selectedFile === source.path && selected?.version !== source.version;
  const readOnlyFormat = Boolean(preview && lineEnding(preview.text) === null);

  async function changePermission(enable: boolean) {
    if (action.current) return;
    const request = new AbortController();
    action.current = request;
    setError("");
    setBusy(true);
    try {
      permissionRequest.current?.abort();
      const updated = await changeLocalWritePermission(client, projectId, enable, request.signal);
      if (!request.signal.aborted) {
        permissionRequest.current?.abort();
        setPermission(updated);
        setEnablePrompt(false);
        if (!enable) setProposal(undefined);
      }
    } catch (problem) {
      if (!request.signal.aborted) setError(errorText(problem));
    } finally {
      if (!request.signal.aborted) { action.current = undefined; setBusy(false); }
    }
  }

  function edit(file: LocalFolderPreview) {
    setError("");
    setDraft({ source: file, kind: "text", text: plainText(file.text), name: "", alternate: false });
  }

  function create(kind: Draft["kind"]) {
    setError("");
    setDraft({ kind, text: "", name: "", alternate: true });
  }

  function prepare() {
    if (!draft || !writable) return;
    const replacing = draft.source && !draft.alternate;
    const name = draft.name.trim();
    if (!replacing && (!name || name.includes("/") || name.includes("\\"))) {
      setError("请输入单个新名称。");
      return;
    }
    const path = replacing ? draft.source!.path : [directory, name].filter(Boolean).join("/");
    if (copying && !/\.(txt|md)$/i.test(name)) {
      setError("新文件名须以 .txt 或 .md 结尾。");
      return;
    }
    let intent: LocalWriteIntent;
    if (draft.kind === "directory") {
      intent = { kind: "mkdir", path };
    } else {
      const body = copying ? copyText : serialize(draft.text, draft.source);
      if (body === null || encode.encode(body).length > 64 * 1024) {
        setError(body === null ? "该文件的混合换行暂只能预览。" : "文本超过 64 KiB 的保存限制。");
        return;
      }
      intent = replacing
        ? { kind: "replace_text", path, text: body, expected_version: draft.source!.version }
        : { kind: "create_text", path, text: body };
    }
    setError("");
    const label = replacing ? "保存到原文件" : draft.kind === "directory" ? "新建文件夹" : "另存为新文件";
    setProposal({ intent, label: label + " · " + path });
  }

  async function operation(submission: Operation, checkOnly = false) {
    if (action.current) return;
    const request = new AbortController();
    action.current = request;
    const previous = last;
    setBusy(true);
    setError("");
    setLast({ operation: submission });
    try {
      const receipt = checkOnly
        ? await localWriteReceipt(client, projectId, submission.id, request.signal)
        : await executeLocalWrite(client, projectId, submission.intent, submission.id, request.signal);
      if (request.signal.aborted) return;
      if (receipt.idempotency_key !== submission.id) throw new Error("Unexpected operation receipt");
      setLast({ operation: submission, receipt });
      if (receipt.status === "applied") {
        if (submission.intent.kind !== "undo") setDraft(undefined);
        onApplied?.(submission.intent, receipt);
      } else {
        setError(outcomeText(receipt));
        if (receipt.reason === "authorization_required") void refreshPermission();
      }
    } catch (problem) {
      if (!request.signal.aborted) {
        if (problem instanceof HarnessError && [400, 403, 404, 409, 422].includes(problem.status)) {
          setLast(previous);
          setError(errorText(problem));
          void refreshPermission();
        } else {
          setError("暂未收到最终回执。请查询原操作结果。");
        }
      }
    } finally {
      if (!request.signal.aborted) { action.current = undefined; setBusy(false); }
    }
  }

  const mayCheck = last && (!last.receipt || last.receipt.status === "unknown");
  const mayUndo = last && last.operation.intent.kind !== "undo"
    && (last.receipt?.status === "applied" || (mayCheck && last.operation.intent.kind === "replace_text"));
  const editing = draft && writable;

  return <section className="dara-local-editor" aria-label="本机写入">
    <div className="dara-harness-row dara-local-editor-actions">
      {writable ? <>
        <span>本机写权限至 {new Date(permission!.expires_at!).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}</span>
        {!copying && <button className="dara-secondary" type="button" disabled={busy} onClick={() => void changePermission(false)}>关闭写权限</button>}
      </> : <>
        <p role="status">{permission?.enabled
          ? copying ? "当前为只读。启用本机编辑后可核对新文件名。" : "当前为只读。"
          : permissionFailed ? "暂时无法核验本机写权限。" : "正在核验本机写权限…"}</p>
        {permissionFailed && <button type="button" className="dara-secondary" disabled={busy}
          onClick={() => void refreshPermission()}>重查写权限</button>}
        {permission?.enabled && <button className="dara-secondary" type="button" disabled={busy || enablePrompt}
          onClick={() => setEnablePrompt(true)}>启用本机编辑</button>}
      </>}
      {writable && !draft && !copying && <>
        {preview && !readOnlyFormat && <button className="dara-secondary" type="button" disabled={busy}
          onClick={() => edit(preview)}>编辑文本</button>}
        <button className="dara-secondary" type="button" disabled={busy} onClick={() => create("text")}>新建文本</button>
        <button className="dara-secondary" type="button" disabled={busy} onClick={() => create("directory")}>新建文件夹</button>
      </>}
    </div>
    {readOnlyFormat && <p>此文件混用多种换行，当前可预览。</p>}
    {enablePrompt && permission?.enabled && <div className="dara-local-editor-confirm">
      <p>允许当前项目在接下来的 10 分钟内申请写入此电脑上的已授权文件夹。每次保存、新建和撤销均需确认。</p>
      <div className="dara-harness-row dara-local-editor-actions">
        <button className="dara-secondary" type="button" disabled={busy} onClick={() => void changePermission(true)}>确认启用</button>
        <button className="dara-secondary" type="button" disabled={busy} onClick={() => setEnablePrompt(false)}>取消</button>
      </div>
    </div>}
    {draft && <div className="dara-local-editor-draft">
      {source && <p>编辑 {source.path}</p>}
      {conflict && <div role="status">
        <p>{selected ? "磁盘版本已变化，草稿仍保留。" : "原文件暂不可读取，草稿仍保留。"}</p>
        {selected && <>
          <details><summary>对照磁盘与草稿</summary>
            <div className="dara-local-editor-diff"><div><h5>磁盘当前内容</h5><pre>{selected.text}</pre></div>
              <div><h5>待保存草稿</h5><pre>{draft.text}</pre></div></div>
          </details>
          <button className="dara-secondary" type="button" disabled={busy || Boolean(proposal)}
            onClick={() => edit(selected)}>重载磁盘版本并放弃草稿</button>
        </>}
      </div>}
      {draft.kind === "text" && !copying && <label>草稿内容<textarea value={draft.text} rows={7}
        disabled={!editing || busy || Boolean(proposal)}
        onChange={event => setDraft({ ...draft, text: event.target.value })} /></label>}
      {(!source || draft.alternate) && <label>{draft.kind === "text" ? "文件名" : "文件夹名"}
        <input value={draft.name} placeholder={draft.kind === "text" ? "例如：记录.md" : undefined} maxLength={180}
          disabled={!editing || busy || Boolean(proposal)}
          onChange={event => setDraft({ ...draft, name: event.target.value })} /></label>}
      <div className="dara-harness-row dara-local-editor-actions">
        <button className="dara-secondary" type="button"
          disabled={!editing || busy || Boolean(proposal) || Boolean(copying && mayCheck) || Boolean(source && !draft.alternate && (conflict || checkingPreview))}
          onClick={prepare}>{source ? (draft.alternate ? "核对另存" : "核对保存") : "核对新建"}</button>
        {source && !draft.alternate && <button className="dara-secondary" type="button" disabled={!writable || busy || Boolean(proposal)}
          onClick={() => setDraft({ ...draft, alternate: true })}>另存为新文件</button>}
        {!copying && <button className="dara-secondary" type="button" disabled={busy || Boolean(proposal)}
          onClick={() => { setDraft(undefined); setError(""); }}>放弃草稿</button>}
      </div>
    </div>}
    {proposal && <div className="dara-local-editor-confirm">
      <p>{proposal.label}</p>
      <div className="dara-harness-row dara-local-editor-actions">
        <button className="dara-secondary" type="button" disabled={busy || !writable} onClick={() => {
          setProposal(undefined);
          void operation({ ...proposal, id: key() });
        }}>确认执行</button>
        <button className="dara-secondary" type="button" disabled={busy} onClick={() => setProposal(undefined)}>取消操作</button>
      </div>
    </div>}
    {last && <div className="dara-harness-row dara-local-editor-actions">
      {last.receipt?.status === "applied" && <span role="status">已在本机核实：{last.receipt.path}</span>}
      {mayCheck && <button className="dara-secondary" type="button" disabled={busy}
        onClick={() => void operation(last.operation, true)}>查询操作结果</button>}
      {mayUndo && writable && <button className="dara-secondary" type="button" disabled={busy || Boolean(proposal)}
        onClick={() => setProposal({
          intent: { kind: "undo", previous_id: last.operation.id },
          label: (last.receipt?.status === "applied" ? "核对撤销" : "检查并尝试恢复原文件") + " · " + last.operation.label,
        })}>{last.receipt?.status === "applied" ? "撤销上次操作" : "恢复原文件"}</button>}
      {mayCheck && <code title="可用于核对回执的操作编号">{last.operation.id}</code>}
    </div>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
