import { useEffect, useRef, useState } from "react";
import { HarnessError, key, pathId, type HarnessClient } from "./harnessClient";
import type { LocalFolderEntry } from "./harnessLocalFolderTreeApi";
import { executeLocalWrite, localWriteReceipt, type LocalWriteReceipt } from "./harnessLocalFolderWriteApi";

type Source = { path: string; kind: "file" | "directory"; expected_version: string; table_binding: "not_table" | "local_record" | "unknown" };
type Move = { path: string; target: string; expected_version: string };
const route = (project: string) => "/projects/" + pathId(project) + "/local-folder/writes/move";

export function LocalFolderMove({ client, project, directory, entries, onMoved, writable }: {
  client: HarnessClient;
  project: string;
  directory: string;
  entries: LocalFolderEntry[];
  writable: boolean;
  onMoved: (receipt: LocalWriteReceipt) => void;
}) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [source, setSource] = useState<Source>();
  const [target, setTarget] = useState("");
  const [review, setReview] = useState<Move>();
  const [notice, setNotice] = useState("");
  const [issue, setIssue] = useState("");
  const [busy, setBusy] = useState(false);
  const [last, setLast] = useState<{ id: string; receipt?: LocalWriteReceipt }>();
  const [undo, setUndo] = useState(false);
  const [undoKey, setUndoKey] = useState("");
  const action = useRef<AbortController>(undefined);
  useEffect(() => () => action.current?.abort(), [client, project]);

  async function run(work: (signal: AbortSignal) => Promise<void>) {
    if (action.current) return;
    const abort = new AbortController();
    action.current = abort;
    setBusy(true);
    setIssue("");
    setNotice("");
    try {
      await work(abort.signal);
    } catch (error) {
      if (!abort.signal.aborted) setIssue(error instanceof HarnessError ? error.message : "未收到回执，请查询原操作。");
    } finally {
      if (!abort.signal.aborted) { action.current = undefined; setBusy(false); }
    }
  }

  function check(receipt: LocalWriteReceipt, restored = false) {
    if (receipt.status === "applied") {
      setSource(undefined);
      setTarget("");
      setNotice((restored ? "已恢复原名和位置：" : "已在本机核实新位置：") + receipt.target);
      onMoved(receipt);
    } else {
      const errors: Record<string, string> = {
        source_changed: "来源已被移动或编辑，请重新核对文件。",
        target_exists: "目标名称已被占用，已保留两方文件。",
        unsafe_path: "目标必须位于同一个已授权文件夹内。",
        directory_move_not_supported: "当前无法安全移动目录。",
        operation_missing: "未找到这条操作。可以重新核对来源。",
      };
      setIssue(receipt.status === "unknown" ? "改名或移动结果待核实。请查同一回执。"
        : errors[receipt.reason ?? ""] ?? "操作未完成，请检查当前文件与权限。");
    }
  }

  async function readSource(signal: AbortSignal) {
    const relative = [directory, name].filter(Boolean).join("/");
    const result = await client.get<Source>(route(project) + "?" + new URLSearchParams({ path: relative }), signal);
    if (result.path !== relative) throw new Error("Unexpected source");
    if (!signal.aborted) { setSource(result); setTarget(""); }
  }

  async function move(signal: AbortSignal) {
    if (!review) return;
    const id = key();
    setReview(undefined);
    setLast({ id });
    try {
      const receipt = await client.write<LocalWriteReceipt>(route(project), "POST", { ...review, confirm: true }, id, signal);
      if (!signal.aborted) { setLast({ id, receipt }); check(receipt); }
    } catch (error) {
      if (!signal.aborted && error instanceof HarnessError && [400, 403, 404, 409].includes(error.status)) setLast(undefined);
      throw error;
    }
  }

  async function restore(signal: AbortSignal, lookup = false) {
    if (!last) return;
    const id = undoKey || key();
    setUndoKey(id);
    const receipt = lookup ? await localWriteReceipt(client, project, id, signal)
      : await executeLocalWrite(client, project, { kind: "undo", previous_id: last.id }, id, signal);
    if (signal.aborted) return;
    check(receipt, true);
    if (receipt.status === "applied") { setUndo(false); setLast(undefined); }
    if (receipt.status !== "unknown") setUndoKey("");
  }

  return <section aria-label="本机改名和移动" className="dara-local-editor">
    {!open && <button type="button" className="dara-secondary" onClick={() => setOpen(true)}>改名或移动文件</button>}
    {open && <div className="dara-local-editor-draft">
      <label>所在目录中的文件或文件夹<select value={name} disabled={busy || Boolean(review)}
        onChange={event => { setName(event.target.value); setSource(undefined); setTarget(""); }}>
        <option value="">选择条目</option>
        {entries.map(entry => <option key={entry.name} value={entry.name}>{entry.name}</option>)}
      </select></label>
      <div className="dara-harness-row dara-local-editor-actions">
        <button type="button" className="dara-secondary" disabled={!name || busy || Boolean(review)}
          onClick={() => void run(readSource)}>核对来源</button>
        <button type="button" className="dara-secondary" disabled={busy || Boolean(review)}
          onClick={() => { setOpen(false); setSource(undefined); setName(""); }}>关闭移动面板</button>
      </div>
      {source?.kind === "directory" && <p>可能有其他程序在目录中新增文件，当前仅支持移动单个文件。</p>}
      {source?.kind === "file" && <>
        <p>来源 {source.path} · 版本 {source.expected_version.slice(0, 12)}</p>
        {source.table_binding === "local_record" && <p>此路径有本机表同步记录。移动后原绑定不会自动跟随，请到项目中核对同步关联。</p>}
        {source.table_binding === "unknown" && <p>当前无法确认此表是否绑定。移动后请核对项目中的表与同步关联。</p>}
        <label>目标相对路径<input value={target} maxLength={512} placeholder="子目录/新文件名"
          disabled={busy || Boolean(review)} onChange={event => setTarget(event.target.value)} /></label>
        <button type="button" className="dara-secondary" disabled={busy || Boolean(review) || !target || target === source.path}
          onClick={() => setReview({ path: source.path, target, expected_version: source.expected_version })}>核对改名或移动</button>
      </>}
      {review && <div className="dara-local-editor-confirm">
        <p>{review.path} → {review.target}</p>
        <div className="dara-harness-row dara-local-editor-actions">
          {!writable && <p>请先启用本机编辑，再确认移动。</p>}
          <button type="button" className="dara-secondary" disabled={busy || !writable}
            onClick={() => void run(move)}>确认改名或移动</button>
          <button type="button" className="dara-secondary" disabled={busy} onClick={() => setReview(undefined)}>取消</button>
        </div>
      </div>}
    </div>}
    {last && (!last.receipt || last.receipt.status === "unknown") &&
      <button type="button" className="dara-secondary" disabled={busy} onClick={() => void run(async signal => {
        const receipt = await localWriteReceipt(client, project, last.id, signal);
        if (!signal.aborted) { setLast({ id: last.id, receipt }); check(receipt); }
      })}>查询移动回执</button>}
    {last?.receipt?.status === "applied" && <div className="dara-harness-row dara-local-editor-actions">
      {!undo && <button type="button" className="dara-secondary" disabled={busy || !writable}
        onClick={() => setUndo(true)}>撤销改名或移动</button>}
      {undo && (undoKey ? <button type="button" className="dara-secondary" disabled={busy}
        onClick={() => void run(signal => restore(signal, true))}>查询撤销回执</button>
        : <button type="button" className="dara-secondary" disabled={busy || !writable}
          onClick={() => void run(signal => restore(signal))}>确认恢复原路径</button>)}
    </div>}
    {notice && <p role="status">{notice}</p>}
    {issue && <p role="alert">{issue}</p>}
  </section>;
}
