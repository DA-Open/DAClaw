import { useEffect, useState } from "react";
import { key, pathId, type HarnessClient } from "./harnessClient";

type Preview = { prompt: string; prompt_sha256: string; revision: number; source_id: string };
type Receipt = { task_id: string; reply_id: string };
type Props = { client: HarnessClient; project: string; source: string; revision: number };

const formulaPath = (project: string, cid: string) =>
  "/projects/" + pathId(project) + "/conversations/" + pathId(cid) + "/workbook-formulas";

export function DownloadFormula({client, project, cid, source, revision, message}: Props & {cid: string; message: string}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function download() {
    setError(""); setBusy(true);
    try {
      const blob = await client.formulaCopy(formulaPath(project, cid), {
        source_id: source, expected_revision: revision, message_id: message,
      });
      const anchor = document.createElement("a");
      anchor.href = URL.createObjectURL(blob);
      anchor.download = "formula-copy.xlsx";
      anchor.click();
      window.setTimeout(() => URL.revokeObjectURL(anchor.href), 30000);
    } catch (e) {
      setError(e instanceof Error ? e.message : "下载失败，请核对原表版本。");
    } finally { setBusy(false); }
  }
  return <>
    <button type="button" className="dara-secondary" disabled={busy}
      onClick={() => void download()}>{busy ? "正在校验…" : "校验并下载副本"}</button>
    {error && <p role="alert">{error}</p>}
  </>;
}

export function HarnessFormulaCopy({client, project, source, revision}: Props) {
  const [instruction, setInstruction] = useState("");
  const [cid, setCid] = useState("");
  const [preview, setPreview] = useState<Preview>();
  const [operation, setOperation] = useState("");
  const [receipt, setReceipt] = useState<Receipt>();
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const base = (id: string) => formulaPath(project, id);
  const input = { source_id: source, expected_revision: revision };

  useEffect(() => {
    if (!receipt) return;
    const ctrl = new AbortController();
    let timer = 0;
    async function check(id: string) {
      try {
        const task = await client.get<{ status: string }>("/tasks/" + pathId(id), ctrl.signal);
        if (ctrl.signal.aborted) return;
        setStatus(task.status);
        setError("");
        if (["succeeded", "failed", "cancelled"].includes(task.status)) return;
      } catch {
        if (ctrl.signal.aborted) return;
        setError("暂时查不到任务状态，正在重试。");
      }
      timer = window.setTimeout(() => void check(id), 2500);
    }
    void check(receipt.task_id);
    return () => { ctrl.abort(); window.clearTimeout(timer); };
  }, [client, receipt]);

  async function run(action: () => Promise<void>) {
    setError(""); setBusy(true);
    try { await action(); }
    catch (e) { setError(e instanceof Error ? e.message : "操作失败，请刷新项目重试。"); }
    finally { setBusy(false); }
  }
  async function prepare() {
    const id = cid || (await client.write<{id: string}>("/conversations", "POST", {
      project_id: project, title: "Excel 公式副本",
    })).id;
    setCid(id);
    const view = await client.write<Preview>(base(id) + "/prompt", "POST", {...input, instruction: instruction.trim()});
    if (view.source_id !== source || view.revision !== revision || !view.prompt_sha256 || !view.prompt)
      throw new Error("表格版本已变化，请刷新后重新预览。");
    setOperation(key()); setPreview(view);
  }
  async function submit() {
    if (!preview) return;
    const response = await client.write<Receipt>(base(cid) + "/submit", "POST", {
      ...input, instruction: instruction.trim(), prompt_sha256: preview.prompt_sha256,
    }, operation);
    setReceipt(response);
  }
  const failed = status === "failed" || status === "cancelled";
  return <section className="dara-project-overview" aria-label="填充 Excel 公式">
    <h4>生成公式副本 · 版本 {revision}</h4>
    <p>仅支持不超过 2 MiB 的简单单工作表。只填空白单元格，原文件保持不变。</p>
    {!receipt && <>
      <textarea aria-label="公式要求" placeholder="例如，按单价和数量补齐总价列" rows={2}
        maxLength={2000} value={instruction} disabled={busy} onChange={e => { setInstruction(e.target.value); setPreview(undefined); }}/>
      {preview ? <>
        <p>以下内容会发到项目对话，由当前模型处理。请先核对表内数据。</p>
        <pre style={{maxHeight: "12rem", overflow: "auto", whiteSpace: "pre-wrap", overflowWrap: "anywhere"}}>{preview.prompt}</pre>
        <div className="dara-project-toolbar">
          <button type="button" className="dara-secondary" disabled={busy} onClick={() => setPreview(undefined)}>返回修改</button>
          <button type="button" className="dara-secondary" disabled={busy} onClick={() => void run(submit)}>确认发送</button>
        </div>
      </> : <div><button type="button" className="dara-secondary" disabled={busy || !instruction.trim()}
            onClick={() => void run(prepare)}>{cid ? "预览发送内容" : "新建项目对话并预览"}</button></div>}
    </>}
    {receipt && <div className="dara-project-toolbar">
      <span role="status">{failed ? "任务未完成" : status === "succeeded" ? "打开副本时由表格应用重算" : "正在生成公式…"}</span>
      {status === "succeeded" && <DownloadFormula client={client} project={project} cid={cid}
        source={source} revision={revision} message={receipt.reply_id}/>}
      {(failed || status === "succeeded") && <button type="button" className="dara-secondary" disabled={busy}
        onClick={() => {setStatus(""); setReceipt(undefined); setPreview(undefined); setError(""); setCid("");}}>重新填写</button>}
    </div>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
