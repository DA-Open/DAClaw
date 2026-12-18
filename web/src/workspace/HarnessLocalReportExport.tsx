import { useEffect, useState } from "react";
import { pathId, type HarnessClient } from "./harnessClient";
import { useLocalWriteLease } from "./useLocalWriteLease";

type Access = { enabled: boolean; permission: "read_only" | "writable"; expires_at?: string | null };
type Preview = { operation_key: string; path: string; text: string; sha256: string; size_bytes: number };
type Receipt = { path?: string; version?: string; status: string; reason?: string };

export function LocalReportExport({ client, projectId, conversationId, messageId, artifactId }: {
  client: HarnessClient; projectId: string; conversationId: string; messageId: string; artifactId: string;
}) {
  const base = "/projects/" + pathId(projectId) + "/local-folder";
  const [access, setAccess] = useState<Access>();
  const writable = useLocalWriteLease(access);
  const [open, setOpen] = useState(false);
  const [filename, setFilename] = useState("核验报告.md");
  const [preview, setPreview] = useState<Preview>();
  const [receipt, setReceipt] = useState<Receipt>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const abort = new AbortController();
    void client.get<Access>(base + "/reports", abort.signal).then(value => {
      if (!abort.signal.aborted) setAccess(value);
    }).catch(() => undefined);
    return () => abort.abort();
  }, [base, client]);

  async function run(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setError("");
    try { await action(); }
    catch (problem) { setError(problem instanceof Error ? problem.message : "操作结果待核对。"); }
    finally { setBusy(false); }
  }

  if (!access?.enabled) return null;
  if (!open) return <button type="button" className="dara-secondary" onClick={() => setOpen(true)}>核对并另存到本机</button>;
  return <section aria-label="本机另存核验报告">
    <p>将在授权项目的 DaraExports 文件夹中新建报告。若目录还不存在，会先为此次保存创建。</p>
    <label>报告文件名 <input value={filename} maxLength={160} disabled={busy || Boolean(preview)}
      onChange={event => setFilename(event.target.value)} /></label>
    {!preview && <button type="button" disabled={busy || !filename.trim()} onClick={() => void run(async () => {
      setPreview(await client.write<Preview>(base + "/reports/preview", "POST", {
        filename, conversation_id: conversationId, message_id: messageId, artifact_id: artifactId,
      }));
    })}>预览核验报告</button>}
    {preview && <><p>{preview.path} · {preview.size_bytes} 字节 · <code title={preview.sha256}>{preview.sha256.slice(0, 12)}</code></p>
      <pre>{preview.text}</pre></>}
    {preview && !receipt && !writable && <button type="button" disabled={busy} onClick={() => {
      if (window.confirm("允许在当前本机项目中执行已确认的写入？")) void run(async () => {
        setAccess(await client.write<Access>(base + "/writes/access", "POST", { confirm: true }));
      });
    }}>启用本机写权限</button>}
    {preview && !receipt && <button type="button" className="dara-primary" disabled={busy || !writable}
      onClick={() => void run(async () => {
        const result = await client.write<Receipt>(base + "/reports/apply", "POST", { confirm: true }, preview.operation_key);
        if (result.reason === "authorization_required") setAccess({ enabled: true, permission: "read_only" });
        else setReceipt(result);
      })}>确认另存报告</button>}
    {preview && receipt?.status !== "applied" && <button type="button" disabled={busy} onClick={() => void run(async () => {
      const status = await client.get<Receipt>(base + "/writes/operations/" + pathId(preview.operation_key));
      if (status.reason === "operation_missing") setError("暂无已执行回执。可用原操作再次确认。");
      else setReceipt(status);
    })}>查询原保存回执</button>}
    {receipt?.status === "applied" && <p role="status">已回读新报告 {receipt.path}。
      {receipt.version && <code title={receipt.version}>版本 {receipt.version.slice(0, 12)}</code>}</p>}
    {receipt && receipt.status !== "applied" && <p role="alert">{receipt.reason === "target_exists"
      ? "同名文件已存在。请输入新的文件名。" : "操作未确认写入，请先查询原回执。"}</p>}
    {(preview || error) && <button type="button" disabled={busy} onClick={() => {
      setPreview(undefined); setReceipt(undefined); setError("");
    }}>重新核对</button>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
