import { useEffect, useRef, useState, type ReactNode } from "react";
import { Download } from "lucide-react";
import { Dialog } from "./components";
import { HarnessTransformRegistration } from "./HarnessTransformRegistration";
import { convPath, pathId } from "./harnessClient";
import type { Artifact, Conversation, Flow, HarnessClient, Message } from "./harnessClient";

type Sample = { columns: (string | { name: string })[]; column_count: number; rows: (string | null)[][];
  row_count?: number; revision?: number; row_count_capped?: boolean; sql?: string; sql_truncated?: boolean };
type Evidence = {
  sources: { name: string; revision: number; derived?: boolean; sample?: Sample | null }[];
  output?: Sample | null;
  nodes: { id: string; name: string; upstream: string[]; row_count?: number; sql?: string; sql_truncated?: boolean }[];
  queries: Sample[];
};
type Artifacts = { items: (Artifact & { grain_review_required?: boolean })[]; evidence?: Evidence };
type Loaded = { type: "text"; title: string; value: string } | { type: "html"; title: string; document: string; scripts: boolean; chart: boolean }
  | { type: "evidence"; title: string; value: Evidence };
type FileView = Exclude<Loaded, { type: "evidence" }>;
const labels = { chart: "图表", report: "HTML 报告", result: "结果正文" };

const values = (value: unknown): value is Record<string, unknown>[] =>
  Array.isArray(value) && value.every(row => row && typeof row === "object" && !Array.isArray(row));

const cellLabel = (cell: unknown) => cell == null ? "空值" : cell === "" ? "空白" : String(cell);

const sha256 = async (text: string) => new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)));

async function htmlPreview(title: string, value: string, hash: string, chart: boolean, verified?: string): Promise<FileView> {
  const policy = ["default-src 'none'", "style-src 'unsafe-inline'", "img-src data:", "font-src data:", "form-action 'none'", "base-uri 'none'"];
  let scripts = false;
  if (verified) {
    if (verified !== hash) throw new Error("产物与服务端已核验的内容不一致。");
    const template = document.createElement("template");
    template.innerHTML = value;
    const inline = [...template.content.querySelectorAll("script:not([src])")];
    const hashes = await Promise.all(inline.map(async script =>
      `'sha256-${btoa(String.fromCharCode(...await sha256(script.textContent ?? "")))}'`));
    if (hashes.length) {
      policy.push("script-src " + [...new Set(hashes)].join(" "));
      scripts = true;
    }
  }
  const csp = '<meta http-equiv="Content-Security-Policy" content="' + policy.join("; ") + '">';
  const documentHtml = /^\s*<!doctype html>/i.test(value)
    ? value.replace(/^(\s*<!doctype html>)/i, "$1" + csp) : csp + value;
  return { type: "html", title, document: documentHtml, scripts, chart };
}

function saveFile(file: FileView) {
  let blob: Blob;
  if (file.type === "html") {
    const wrapper = document.implementation.createHTMLDocument(file.title);
    const frame = wrapper.createElement("iframe");
    frame.title = file.title;
    frame.setAttribute("sandbox", file.scripts ? "allow-scripts" : "");
    frame.referrerPolicy = "no-referrer";
    frame.srcdoc = file.document;
    frame.style.cssText = "position:fixed;inset:0;width:100%;height:100%;border:0";
    wrapper.body.append(frame);
    wrapper.head.insertAdjacentHTML("afterbegin", '<meta charset="utf-8">');
    blob = new Blob(["<!doctype html>\n", wrapper.documentElement.outerHTML], { type: "text/html;charset=utf-8" });
  } else blob = new Blob([file.value], { type: "text/plain;charset=utf-8" });
  const anchor = document.createElement("a");
  anchor.href = URL.createObjectURL(blob);
  anchor.download = file.title + (file.type === "html" ? ".html" : ".txt");
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(anchor.href), 30000);
}

export function HarnessArtifacts({ client, conversation, message, flow, mode, renderFullText }: {
  renderFullText?: (text: string) => ReactNode;
  client: HarnessClient; conversation: Conversation; message: Message; flow?: Flow; mode?: Message["mode"];
}) {
  const [artifacts, setArtifacts] = useState<Artifacts>();
  const [attempt, setAttempt] = useState(0);
  const [listError, setListError] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<Loaded>();
  const hashes = useRef(new Map<string, string>());
  const generation = useRef(0);
  const retry = useRef<(() => void) | undefined>(undefined);
  const path = convPath(conversation.id) + "/messages/" + pathId(message.id) + "/artifacts";
  const summaryPath = mode === "analysis" || flow ? path + "?evidence=summary" : path;

  useEffect(() => {
    setPreview(undefined);
    setError("");
    setLoading(false);
    retry.current = undefined;
    const entries = hashes.current;
    const nextGeneration = generation.current + 1;
    return () => { generation.current = nextGeneration; entries.clear(); };
  }, [client, path, message.result_ref]);

  useEffect(() => {
    setArtifacts(undefined);
    setListError("");
    if (message.status !== "succeeded" || (mode === "text" && message.text)) return;
    const abort = new AbortController();
    void client.get<Artifacts>(summaryPath, abort.signal).then(result => {
      if (!abort.signal.aborted) setArtifacts(result);
    }).catch(problem => { if (!abort.signal.aborted) setListError(String(problem)); });
    return () => abort.abort();
  }, [client, message.status, message.result_ref, message.text, mode, summaryPath, attempt]);

  async function read(load: () => Promise<Loaded>, download = false) {
    const start = generation.current;
    retry.current = () => { void read(load, download); };
    setLoading(true);
    setError("");
    try {
      const loaded = await load();
      if (start !== generation.current) return;
      if (download && loaded.type !== "evidence") saveFile(loaded);
      else setPreview(loaded);
    } catch (problem) { if (start === generation.current) setError(String(problem)); }
    finally { if (start === generation.current) setLoading(false); }
  }

  function fileButtons(title: string, url: string, artifact?: Artifact) {
    const load = async (): Promise<FileView> => {
      const start = generation.current;
      const { value, hash } = await client.messageArtifact(url);
      if (start !== generation.current) throw new Error("对话已切换。");
      const previous = hashes.current.get(url);
      if (previous && previous !== hash) throw new Error("当前内容与此前读取的版本不一致。");
      const file: FileView = artifact?.media_type.startsWith("text/html")
        ? await htmlPreview(title, value, hash, artifact.kind === "chart", artifact.verified_html_hash)
        : { type: "text", title, value };
      hashes.current.set(url, hash);
      return file;
    };
    return <span key={url} className="dara-artifact-file">
      <button type="button" disabled={loading} onClick={() => void read(load)}>{title}</button>
      {artifact?.kind !== "result" && <button type="button" disabled={loading} aria-label={"下载" + title} title={"下载" + title} onClick={() => void read(load, true)}>
        <Download size={15} />
      </button>}
    </span>;
  }
  if (message.status !== "succeeded") {
    if (flow?.transform_status !== "succeeded" || !["failed", "cancelled"].includes(message.status ?? "")) return null;
    return <HarnessTransformRegistration client={client} taskId={flow.transform_task_id} />;
  }
  const published = artifacts?.items.filter(item =>
    item.kind !== "result" || (!message.text && !(message.preview_truncated && message.full_text_url))) ?? [];
  const transformId = message.fixed_job ? undefined : (flow?.transform_task_id || (mode === "transform" ? message.task_id : undefined));
  const hasEvidence = !!(artifacts?.evidence?.sources.length || artifacts?.evidence?.output);
  const hasFullText = message.preview_truncated && !!message.full_text_url;
  if (!published.length && !hasEvidence && !hasFullText && !listError && !transformId) return null;
  return <section className="dara-data-artifacts" aria-label="本轮产物">
    <div>
      {published.map(item => item.grain_review_required
        ? <span key={item.url} className="dara-artifact-file" role="status">
          {labels[item.kind]}口径待核。重新计算后可预览和下载。
        </span>
        : fileButtons(labels[item.kind], item.url, item))}
      {hasFullText && fileButtons("完整正文", message.full_text_url!)}
      {transformId && <HarnessTransformRegistration key={transformId} client={client} taskId={transformId} />}
      {hasEvidence && <button type="button" disabled={loading} onClick={() => { void read(async () => {
        const { evidence } = await client.get<Artifacts>(path + "?evidence=details");
        if (!evidence) throw new Error("这轮没有可读取的计算依据。");
        return { type: "evidence", title: "计算依据", value: evidence };
      }); }}>查看计算依据</button>}
    </div>
    {listError && <p role="alert">{listError} <button type="button" onClick={() => setAttempt(value => value + 1)}>重试读取产物</button></p>}
    {error && <p role="alert">{error} <button type="button" disabled={loading} onClick={() => retry.current?.()}>重试</button></p>}
    {preview && <Dialog title={preview.title} className="dara-data-preview" close={() => setPreview(undefined)}>
      {preview.type === "html" && <HtmlArtifactPreview file={preview} />}
      {preview.type === "text" && (renderFullText?.(preview.value) ?? <pre>{preview.value}</pre>)}
      {preview.type === "evidence" && <ResultEvidence value={preview.value} />}
    </Dialog>}
  </section>;
}

function HtmlArtifactPreview({ file }: { file: Extract<Loaded, { type: "html" }> }) {
  const frame = <iframe sandbox={file.scripts ? "allow-scripts" : ""} referrerPolicy="no-referrer"
    title={file.title} srcDoc={file.document} />;
  if (!file.chart) return frame;
  return <>
    <p className="dara-chart-scroll-hint">可左右滚动查看完整图表。</p>
    <div className="dara-chart-scroll" role="region" aria-label="图表预览" tabIndex={0}>{frame}</div>
  </>;
}

function SampleTable({ value, label }: { value: Sample; label: string }) {
  return <>
    <p>{value.row_count !== undefined && (value.row_count_capped ? `至少 ${value.row_count} 行 · ` : `共 ${value.row_count} 行 · `)}
      {value.column_count} 列。最多显示 3 行、8 列，单元格限 64 字符。</p>
    <PreviewTable value={value} label={label} />
  </>;
}

function ResultEvidence({ value }: { value: Evidence }) {
  return <div className="dara-result-evidence">
    <section>
      <h3>本轮绑定的版本</h3>
      {value.sources.map((source, index) => <div key={index} className="dara-result-evidence-entry">
        <strong>{source.name} · 版本 {source.revision}</strong>
        {source.derived && <p>整理后的表</p>}
        {source.sample && <><p>源表样本</p><SampleTable value={source.sample} label={source.name + "的源表样本"} /></>}
      </div>)}
    </section>
    {value.output && <section>
      <h3>本轮整理结果 · 版本 {value.output.revision}</h3>
      <SampleTable value={value.output} label="整理结果表" />
    </section>}
    {!!value.nodes.length && <section>
      <h3>整理步骤与血缘</h3>
      <ol className="dara-lineage">{value.nodes.map((node, index) => <li key={index}>
        <strong>{node.name}{node.row_count === undefined ? "" : ` · ${node.row_count} 行`}</strong>
        {node.upstream.length > 0 && <span>上游 {node.upstream.map(id => value.nodes.find(item => item.id === id)?.name ?? id).join("、")}</span>}
        {node.sql && <details><summary>整理 SQL</summary><pre>{node.sql}{node.sql_truncated ? "…" : ""}</pre></details>}
      </li>)}</ol>
    </section>}
    {value.queries.length > 0 ? <section>
      <h3>已核验的分析查询</h3>
      {value.queries.map((query, index) => <div key={index} className="dara-result-evidence-entry">
        <SampleTable value={query} label={`查询 ${index + 1} 的结果样本`} />
        {query.sql && <details><summary>分析 SQL</summary><pre>{query.sql}{query.sql_truncated ? "…" : ""}</pre></details>}
      </div>)}
    </section> : <p>这轮可核验的记录中没有分析 SQL。</p>}
  </div>;
}

export function PreviewTable({ value, label = "结构化表预览" }: { value: unknown; label?: string }) {
  const record = value && typeof value === "object" ? value as Record<string, unknown> : undefined;
  const named = Array.isArray(record?.columns) ? record.columns.flatMap(column =>
    typeof column === "string" ? [column] : typeof column?.name === "string" ? [column.name as string] : []) : [];
  if (named.length && Array.isArray(record?.rows) && record.rows.every(Array.isArray)) {
    return <div className="dara-data-grid"><table aria-label={label}>
      <thead><tr>{named.map((column, index) => <th key={index} scope="col">{column}</th>)}</tr></thead>
      <tbody>{record.rows.map((row: unknown[], index) => <tr key={index}>
        {named.map((_, position) => <td key={position}>{cellLabel(row[position])}</td>)}
      </tr>)}</tbody>
    </table></div>;
  }
  const rows = [record?.rows, record?.preview, record?.sample, value].find(values);
  if (!rows?.length) return <pre>{JSON.stringify(value, null, 2)}</pre>;
  const columns = [...new Set(rows.flatMap(Object.keys))];
  return <div className="dara-data-grid"><table aria-label={label}>
    <thead><tr>{columns.map(column => <th key={column} scope="col">{column}</th>)}</tr></thead>
    <tbody>{rows.map((row, index) => <tr key={index}>{columns.map(column => <td key={column}>{cellLabel(row[column])}</td>)}</tr>)}</tbody>
  </table></div>;
}
