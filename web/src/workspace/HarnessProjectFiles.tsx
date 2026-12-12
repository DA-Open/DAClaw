import { useEffect, useState } from "react";
import { key, pathId, type HarnessClient, type Page, type Project, type Source } from "./harnessClient";
import { Dialog } from "./components";
import { PreviewTable } from "./HarnessArtifacts";
import { loadTablePreview } from "./harnessTable";
import { HarnessProjectOverview } from "./HarnessProjectOverview";

export function HarnessProjectFiles({client, project, close, analyze}: {client: HarnessClient; project: Project; close: () => void; analyze: (s: Source) => void}) {
  const path = "/projects/" + pathId(project.id);
  const [sources, setSources] = useState<Source[]>([]);
  const [candidates, setCandidates] = useState<Source[]>();
  const [details, setDetails] = useState("");
  const [overview, setOverview] = useState<string>();
  const [table, setTable] = useState<{ name: string; value: unknown }>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  const [pending, setPending] = useState<{ file: File; source?: string; request: string }>();
  useEffect(() => {
    const ctrl = new AbortController();
    void client.get<Page<Source>>(path + "/sources", ctrl.signal).then(v => setSources(v.items)).catch(e => { if (!ctrl.signal.aborted) setError(String(e)); });
    return () => ctrl.abort();
  }, [client, path]);
  async function run(work: () => Promise<unknown>) {
    setBusy(true); setError("");
    try { await work(); setSources((await client.get<Page<Source>>(path + "/sources")).items); }
    catch (e) { setError(String(e)); } finally { setBusy(false); }
  }
  function submitUpload(uploading: NonNullable<typeof pending>) {
    setPending(uploading);
    void run(async () => {
      await client.uploadProjectFile(project.id, uploading.file, uploading.source, uploading.request);
      setPending(undefined); setTable(undefined); setDetails("");
    });
  }
  function upload(source?: Source) {
    return <label className="dara-file-action">{source ? "上传新版本" : "上传数据表"}<input type="file" disabled={busy}
      accept=".csv,.tsv,.parquet,.xlsx" onChange={e => {
        const file = e.target.files?.[0]; e.target.value = "";
        if (file) submitUpload({ file, source: source?.id, request: key() });
      }}/></label>;
  }
  return <Dialog title={project.name + " · 项目数据"} close={close} className="dara-harness-settings"><div className="dara-harness-settings-body">
    {error && <p role="alert">{error}</p>}{upload()}
    {pending && !busy && <div className="dara-harness-row">
      <button type="button" className="dara-secondary" onClick={() => submitUpload(pending)}>重试上传 {pending.file.name}</button>
      <button type="button" className="dara-secondary" onClick={() => setPending(undefined)}>取消重试</button>
    </div>}
    <form onSubmit={e => { e.preventDefault(); void run(async () => setCandidates((await client.get<Page<Source>>(path + "/available-sources?q=" + encodeURIComponent(query))).items)); }}>
      <label>查找已授权的数据源<input maxLength={160} value={query} onChange={e => setQuery(e.target.value)} /></label><button disabled={busy} className="dara-secondary">查找数据源</button></form>
    {candidates?.map(c => <button key={c.path} disabled={busy} className="dara-secondary" onClick={() => void run(async () => {
      await client.write(path + "/sources", "POST", {path: c.path}); setCandidates(undefined);
    })}>添加 {c.name || c.path}</button>)}
    {candidates?.length === 0 && <p>没有可添加的匹配数据源。</p>}
    {sources.map(s => <article key={s.id}><h3>{s.name || s.path}</h3>
      <div className="dara-harness-row"><button className="dara-secondary" disabled={!s.available || busy} onClick={() => analyze(s)}>分析此表</button>
        <button type="button" className="dara-secondary" disabled={!s.available || busy} onClick={() => void run(async () => {
          setDetails(""); setTable(undefined);
          setTable({ name: s.name || s.path, value: await loadTablePreview(client, path + "/sources/" + pathId(s.id)) });
        })}>预览数据表</button>
        <button className="dara-secondary" disabled={!s.available || busy} onClick={() => void run(async () => {
          setTable(undefined); setDetails("");
          const data = await client.get<{nodes: {name: string; upstream: string[]}[]}>(path + "/sources/" + pathId(s.id) + "/lineage");
          setDetails(data.nodes.map(node => node.name + (node.upstream.length ? " ← " + node.upstream.join("、") : "（源表）")).join("\n") || "暂无血缘记录。");
        })}>查看血缘</button>
        <button type="button" className="dara-secondary" aria-expanded={overview === s.id} disabled={busy}
          onClick={() => setOverview(value => value === s.id ? undefined : s.id)}>自动概览</button>{upload(s)}
        <button className="dara-secondary" disabled={busy} onClick={() => {
          if (window.confirm("从此项目移除该数据源？")) void run(async () => {
            await client.write(path + "/sources/" + pathId(s.id), "DELETE");
            setDetails(""); setTable(undefined);
          });
        }}>移除</button></div>
      {overview === s.id && <HarnessProjectOverview key={s.id} client={client} endpoint={path + "/sources/" + pathId(s.id) + "/overview"}
        onClose={() => setOverview(undefined)} />}</article>)}
    {!sources.length && <p>项目中暂无数据表。</p>}{details && <pre>{details}</pre>}
    {table && <section aria-label={table.name + " · 数据预览"}><h3>{table.name}</h3><PreviewTable value={table.value} /></section>}
  </div></Dialog>;
}
