import { useEffect, useRef, useState } from "react";
import { key, pathId, type HarnessClient } from "./harnessClient";

type Preview = { path: string; version: string; size_bytes: number };
type Item = Pick<Preview, "path" | "version"> & { index: number; status: string; reason?: string };
type Batch = { id: string; created_at: string; restore_until: string; items: Item[] };
type Recent = { id: string; created_at: string; total: number };
const labels: Record<string, string> = {
  applied: "已回收", restored: "已恢复", pending: "尚未执行", unknown: "待核实", conflict: "冲突未执行", rejected: "未执行",
};

export function LocalFolderRecycle({ client, project, entries, onChanged, writable }: {
  client: HarnessClient; project: string; entries: readonly string[]; onChanged: () => void; writable: boolean;
}) {
  const base = "/projects/" + pathId(project) + "/local-folder/recycle";
  const [selected, setSelected] = useState<string[]>([]);
  const [preview, setPreview] = useState<Preview[]>();
  const [batch, setBatch] = useState<Batch>();
  const [recent, setRecent] = useState<Recent[]>();
  const [issue, setIssue] = useState("");
  const [busy, setBusy] = useState(false);
  const outgoing = useRef<string>(undefined);
  const restoreKeys = useRef(new Map<number, string>());
  const pending = useRef<AbortController>(undefined);
  useEffect(() => () => pending.current?.abort(), [client, base]);

  async function perform(work: (signal: AbortSignal) => Promise<void>) {
    if (pending.current) return;
    const abort = new AbortController();
    pending.current = abort;
    setIssue("");
    setBusy(true);
    try { await work(abort.signal); }
    catch (problem) {
      if (!abort.signal.aborted) setIssue(problem instanceof Error ? problem.message : "暂未收到回执，请查询原操作。");
    } finally {
      pending.current = undefined;
      if (!abort.signal.aborted) setBusy(false);
    }
  }

  const read = (id: string, signal: AbortSignal) => client.get<Batch>(base + "/batches/" + pathId(id), signal);

  async function stage() {
    await perform(async signal => {
      const result = await client.write<{ files: Preview[] }>(base + "/preview", "POST", { paths: selected }, undefined, signal);
      if (signal.aborted) return;
      setPreview(result.files);
      outgoing.current = key();
      setBatch(undefined);
    });
  }

  async function recycle(id: string, files: Pick<Preview, "path" | "version">[]) {
    await perform(async signal => {
      const result = await client.write<Batch>(base + "/batches", "POST", {
        confirm: true, files: files.map(({ path, version }) => ({ path, version })),
      }, id, signal);
      if (signal.aborted) return;
      setBatch(result);
      setPreview(undefined);
      setSelected([]);
      onChanged();
    });
  }

  async function restore(item: Item) {
    if (!batch || !window.confirm("将此文件恢复到原位置？若原位置已有同名内容，将保留现有文件。")) return;
    await perform(async signal => {
      const request = restoreKeys.current.get(item.index) ?? key();
      restoreKeys.current.set(item.index, request);
      const result = await client.write<{ status: string; reason?: string }>(
        base + "/batches/" + pathId(batch.id) + "/restore/" + item.index, "POST", { confirm: true }, request, signal,
      );
      if (signal.aborted) return;
      if (result.status !== "unknown") restoreKeys.current.delete(item.index);
      if (result.status !== "applied") setIssue(result.reason === "target_exists" ? "原位置已有文件，双方均已保留。"
        : result.status === "unknown" ? "恢复结果待核实，请查询后按同一操作重试。" : "当前无法恢复，请检查文件和授权。");
      setBatch(await read(batch.id, signal));
      onChanged();
    });
  }

  return <details aria-label="本机可恢复回收">
    <summary>回收文件</summary>
    <p>每次最多八个普通文件。逐项检查版本后确认。此功能保留受保护副本，不移除项目。</p>
    {entries.length > 0 && <fieldset disabled={busy || Boolean(preview)}>
      <legend>选择当前目录中的文件</legend>
      {entries.map(file => <label key={file}>
        <input type="checkbox" checked={selected.includes(file)} disabled={selected.length >= 8 && !selected.includes(file)}
          onChange={event => setSelected(values => event.target.checked ? [...values, file] : values.filter(value => value !== file))} />
        {file.split("/").at(-1)}
      </label>)}
      <button type="button" className="dara-secondary" disabled={!selected.length} onClick={() => void stage()}>预览回收清单</button>
    </fieldset>}
    {preview && <section aria-label="逐项回收确认">
      <ul>{preview.map(file => <li key={file.path}>{file.path} · {file.size_bytes} 字节 · <code title={file.version}>{file.version.slice(0, 12)}</code></li>)}</ul>
      {!writable && <p>请先启用本机编辑，再确认回收。</p>}
      <button type="button" className="dara-primary" disabled={busy || !writable} onClick={() => void recycle(outgoing.current!, preview)}>确认回收这些文件</button>
      <button type="button" disabled={busy} onClick={() => { setPreview(undefined); outgoing.current = undefined; }}>取消</button>
    </section>}
    <button type="button" className="dara-secondary" disabled={busy} onClick={() => void perform(async signal => {
      const value = await client.get<{ items: Recent[] }>(base + "/batches", signal);
      if (!signal.aborted) setRecent(value.items);
    })}>我的回收记录</button>
    {recent?.length === 0 && <p>没有本机回收记录。</p>}
    {recent?.map(item => <button type="button" className="dara-secondary" key={item.id} disabled={busy}
      onClick={() => void perform(async signal => {
        const result = await read(item.id, signal);
        if (!signal.aborted) { restoreKeys.current.clear(); setBatch(result); }
      })}>{new Date(item.created_at).toLocaleString()} · {item.total} 个文件</button>)}
    {batch && <section aria-label="回收结果">
      <p>网页恢复期限 <time dateTime={batch.restore_until}>{new Date(batch.restore_until).toLocaleString()}</time></p>
      <ul>{batch.items.map(item => <li key={item.index}>
        <span>{item.path} · {labels[item.status] ?? "待核实"}</span>
        {item.status === "applied" && <button type="button" className="dara-secondary" disabled={busy || !writable}
          onClick={() => void restore(item)}>恢复到原位置</button>}
      </li>)}</ul>
      <button type="button" className="dara-secondary" disabled={busy} onClick={() => void perform(async signal => {
        const result = await read(batch.id, signal);
        if (!signal.aborted) setBatch(result);
      })}>查询逐项状态</button>
      {batch.items.some(item => item.status === "pending") && <button type="button" disabled={busy || !writable} onClick={() => {
        if (window.confirm("继续同一批次的未执行项？")) void recycle(batch.id, batch.items);
      }}>确认继续本批次</button>}
    </section>}
    {issue && <p role="alert">{issue}</p>}
  </details>;
}
