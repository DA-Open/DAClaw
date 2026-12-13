import { useCallback, useEffect, useRef, useState } from "react";
import { HarnessError, key, pathId, type HarnessClient } from "./harnessClient";
import { localWriteReceipt, type LocalWriteReceipt } from "./harnessLocalFolderWriteApi";

type RecordView = {
  idempotency_key: string;
  status: LocalWriteReceipt["status"];
  path: string | null;
  recoverable: boolean;
  previous_generation: boolean;
  generation: number;
};
type Restore = { previous: RecordView; key: string };
const base = (project: string) => "/projects/" + pathId(project) + "/local-folder/writes";
const labels = { applied: "已核实写入", rejected: "已拒绝", conflict: "存在冲突", unknown: "待核实" };

export function LocalFolderRecovery({ client, project, onRestored }: {
  client: HarnessClient;
  project: string;
  onRestored: (path: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<RecordView[]>();
  const [restore, setRestore] = useState<Restore>();
  const [pending, setPending] = useState<Restore>();
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [issue, setIssue] = useState("");
  const action = useRef<AbortController>(undefined);

  useEffect(() => () => action.current?.abort(), [client, project]);

  const load = useCallback(async (signal: AbortSignal) => {
    const result = await client.get<{ items: RecordView[] }>(base(project) + "/operations", signal);
    if (!signal.aborted) setItems(result.items);
  }, [client, project]);

  async function run(work: (signal: AbortSignal) => Promise<void>) {
    if (action.current) return;
    const abort = new AbortController();
    action.current = abort;
    setBusy(true);
    setNotice("");
    setIssue("");
    try {
      await work(abort.signal);
    } catch (problem) {
      if (!abort.signal.aborted) {
        if (problem instanceof HarnessError && [401, 403, 404, 409].includes(problem.status)) {
          setItems(undefined);
          setRestore(undefined);
        }
        setIssue(problem instanceof HarnessError ? problem.message : "暂时无法核实，请查询原操作。");
      }
    } finally {
      if (!abort.signal.aborted) { action.current = undefined; setBusy(false); }
    }
  }

  async function recover(action: Restore, signal: AbortSignal, query = false) {
    setRestore(undefined);
    setPending(action);
    const result = query ? await localWriteReceipt(client, project, action.key, signal)
      : await client.write<LocalWriteReceipt>(base(project) + "/recover", "POST",
        { previous_id: action.previous.idempotency_key, confirm: true }, action.key, signal);
    if (signal.aborted) return;
    if (result.status !== "unknown") setPending(undefined);
    if (result.status === "applied" && result.path) {
      setNotice("已在原路径回读恢复的文件：" + result.path);
      onRestored(result.path);
    } else {
      setIssue(result.reason === "target_exists" ? "原名称已被占用，已保留当前文件和受保护的前像。"
        : "未能确认恢复。现有文件与历史回执仍可核对。");
    }
    await load(signal);
  }

  return <section aria-label="本机写入历史" className="dara-local-editor">
    <button type="button" className="dara-secondary" disabled={busy} onClick={() => {
      if (open) setOpen(false);
      else {
        setOpen(true);
        void run(load);
      }
    }}>{open ? "关闭操作历史" : "查看本机操作历史"}</button>
    {open && items && <ul className="dara-local-folder-entries" aria-label="最近本机操作">
      {items.map(item => <li key={item.idempotency_key + "/" + item.generation}
        className="dara-local-editor-draft">
        <div>{item.path ?? item.idempotency_key} · {labels[item.status]}
          {item.previous_generation && " · 旧授权代次"}</div>
        <div className="dara-harness-row dara-local-editor-actions">
          <button type="button" className="dara-secondary" disabled={busy} onClick={() => void run(async signal => {
            const result = await localWriteReceipt(client, project, item.idempotency_key, signal, item.generation);
            if (!signal.aborted) {
              setNotice(result.reason === "original_restored" ? "已恢复受保护原件。" : labels[result.status]);
              await load(signal);
            }
          })}>查询原回执</button>
          {item.recoverable && <button type="button" className="dara-secondary" disabled={busy || Boolean(restore)}
            onClick={() => setRestore({ previous: item, key: key() })}>恢复受保护的原稿</button>}
        </div>
      </li>)}
    </ul>}
    {open && items?.length === 0 && <p>当前项目还没有本机写入记录。</p>}
    {restore && <div className="dara-local-editor-confirm">
      <p>仅在原名称仍空时恢复受保护的前像：{restore.previous.path}。</p>
      <div className="dara-harness-row dara-local-editor-actions">
        <button type="button" className="dara-secondary" disabled={busy}
          onClick={() => void run(signal => recover(restore, signal))}>确认仅恢复前像</button>
        <button type="button" className="dara-secondary" disabled={busy} onClick={() => setRestore(undefined)}>取消恢复</button>
      </div>
    </div>}
    {pending && <button type="button" className="dara-secondary" disabled={busy}
      onClick={() => void run(signal => recover(pending, signal, true))}>查询本次恢复回执</button>}
    {notice && <p role="status">{notice}</p>}
    {issue && <p role="alert">{issue}</p>}
  </section>;
}
