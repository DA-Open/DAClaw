import { useEffect, useRef, useState } from "react";
import { HarnessError, key, pathId, type HarnessClient } from "./harnessClient";
import { useLocalWriteLease } from "./useLocalWriteLease";

type Access = { enabled: boolean; permission: "read_only" | "writable"; expires_at?: string | null; directory_ready: boolean };
type Review = { export_id: string; status: string; path: string; sha256: string; size_bytes: number;
  preview: string; row_count: number | null };
type Outcome = { status: string; sha256?: string; path?: string; reason?: string | null;
  receipt?: { outcome: string; sha256: string } | null };
const mayConfirm = (status: string) => status === "prepared" || status === "approved";

export function LocalCsvExport({ client, project, conversation, message, artifact, sha256 }: {
  client: HarnessClient; project: string; conversation: string; message: string; artifact: string; sha256: string;
}) {
  const folder = "/projects/" + pathId(project) + "/local-folder";
  const base = folder + "/csv-export";
  const [access, setAccess] = useState<Access>();
  const writable = useLocalWriteLease(access);
  const [open, setOpen] = useState(false);
  const [enablePrompt, setEnablePrompt] = useState(false);
  const [filename, setFilename] = useState("核验数据.csv");
  const [proposal, setProposal] = useState<Review>();
  const [status, setStatus] = useState<Outcome>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [attempted, setAttempted] = useState(false);
  const active = useRef<AbortController>(undefined);
  const reviewKey = useRef<string>(undefined);
  const directoryKey = useRef<string>(undefined);
  useEffect(() => {
    const abort = new AbortController();
    void client.get<Access>(base, abort.signal).then(value => {
      if (!abort.signal.aborted) setAccess(value);
    }).catch(() => undefined);
    return () => { abort.abort(); active.current?.abort(); };
  }, [base, client]);

  async function run(action: (signal: AbortSignal) => Promise<void>) {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller;
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(60000)]);
    setBusy(true);
    setError("");
    try { await action(signal); }
    catch (problem) {
      if (!controller.signal.aborted) {
        if (problem instanceof HarnessError && (problem.status === 403 || problem.status === 409)) {
          const checked = await client.get<Access>(base, signal).catch(() => undefined);
          if (checked && !controller.signal.aborted) {
            setAccess(checked);
            if (problem.status === 409 && checked.permission === "read_only") setAttempted(false);
          }
        }
        setError(problem instanceof Error ? problem.message : "未能核验这次 CSV 操作。");
      }
    } finally {
      if (!controller.signal.aborted) { active.current = undefined; setBusy(false); }
    }
  }

  if (!access?.enabled) return null;
  if (!open) return <button type="button" className="dara-secondary" onClick={() => setOpen(true)}>
    {proposal ? "打开原 CSV 另存记录" : "核对并另存 CSV"}</button>;
  const operation = proposal && base + "/" + pathId(proposal.export_id);
  const state = status?.status ?? proposal?.status;
  const written = Boolean(proposal && status?.status === "written" &&
    status.receipt?.outcome === "written" && status.receipt.sha256 === proposal.sha256);
  return <section aria-label="本机另存核验 CSV" className="dara-recovery-section">
    <p>将核验过的 CSV 另存到当前项目下的 DaraExports。已有同名文件会保留。</p>
    {!writable && (!enablePrompt
      ? <button type="button" disabled={busy} onClick={() => setEnablePrompt(true)}>启用本机写权限</button>
      : <><p>启用后，另存这个文件仍需要单独确认。</p>
        <button type="button" disabled={busy} onClick={() => void run(async signal => {
          await client.write(folder + "/writes/access", "POST", { confirm: true }, undefined, signal);
          setAccess(await client.get<Access>(base, signal));
          setEnablePrompt(false);
        })}>确认启用本机写权限</button>
        <button type="button" disabled={busy} onClick={() => setEnablePrompt(false)}>取消启用</button></>)}
    {!access.directory_ready && <button type="button" disabled={busy || !writable}
      onClick={() => void run(async signal => {
        directoryKey.current ??= key();
        await client.write(base + "/initialize", "POST", { confirm: true }, directoryKey.current, signal);
        setAccess(await client.get<Access>(base, signal));
      })}>确认建立 DaraExports</button>}
    <label>CSV 文件名 <input value={filename} maxLength={160} disabled={busy || Boolean(proposal)}
      onChange={event => { setFilename(event.target.value); reviewKey.current = undefined; }} /></label>
    {!proposal && <button type="button" disabled={busy || !filename.trim() || !access.directory_ready}
      onClick={() => void run(async signal => {
        reviewKey.current ??= key();
        const value = await client.write<Review>(base + "/preview", "POST", {
          filename: filename.trim(), conversation_id: conversation, message_id: message, artifact_id: artifact, sha256,
        }, reviewKey.current, signal);
        setProposal(value);
        setStatus(undefined);
        setAttempted(false);
      })}>预览核验 CSV</button>}
    {proposal && <>
      <p>{proposal.path} · {proposal.size_bytes.toLocaleString()} 字节
        {proposal.row_count != null ? " · 数据行 " + proposal.row_count.toLocaleString() + "（不含表头）" : " · 行数未记录"}</p>
      <p>写入摘要 <code>{proposal.sha256}</code></p>
      {proposal.preview && <><h4>文件内容节选</h4><pre>{proposal.preview}</pre></>}
    </>}
    {operation && state && mayConfirm(state) && !attempted &&
      <button type="button" className="dara-primary" disabled={busy || !writable}
        onClick={() => void run(async signal => {
          setAttempted(true);
          const value = await client.write<Outcome>(operation + "/apply", "POST", { confirm: true }, undefined, signal);
          setStatus(value);
          setAttempted(!mayConfirm(value.status));
        })}>确认另存 CSV</button>}
    {operation && !written && <button type="button" disabled={busy} onClick={() => void run(async signal => {
      const value = await client.get<Outcome>(operation, signal);
      setStatus(value);
      setAttempted(!mayConfirm(value.status));
    })}>查询原 CSV 回执</button>}
    {operation && state && mayConfirm(state) && !attempted &&
      <button type="button" disabled={busy} onClick={() => void run(async signal => {
        const value = await client.write<Outcome>(operation, "DELETE", undefined, undefined, signal);
        setStatus(value);
      })}>取消这次另存</button>}
    {written && <p role="status">已核验写入 {status?.path}。</p>}
    {state === "conflict" && <p role="alert">同名文件已存在，原文件仍在。</p>}
    {status?.reason === "confirmation_not_started" && <p role="alert">尚未发出写入许可。请核对本机文件夹后再确认。</p>}
    {state && state !== "conflict" && !written && (attempted || !mayConfirm(state)) &&
      <p role="status">当前回执 {state}。如结果待确认，请查询原操作 <code>{proposal?.export_id}</code>。</p>}
    {proposal && !written && <button type="button" className="dara-secondary" disabled={busy}
      onClick={() => setOpen(false)}>关闭并保留原回执</button>}
    {state && ["conflict", "cancelled", "expired", "not_written"].includes(state) &&
      <button type="button" disabled={busy} onClick={() => {
        reviewKey.current = undefined; setAttempted(false);
        setProposal(undefined); setStatus(undefined); setError("");
      }}>更换文件名并重新核对</button>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
