import { useEffect, useId, useState } from "react";
import { Database, FileSpreadsheet, Laptop, RefreshCw, Search, Upload } from "lucide-react";
import { HarnessError, key, pathId, type HarnessClient, type Page, type Project, type ProjectUpload, type Source } from "./harnessClient";
import type { HarnessCapabilities } from "./harnessCapabilities";
import { Dialog } from "./components";
import { PreviewTable } from "./HarnessArtifacts";
import { loadTablePreview, TablePreviewError, tablePreviewMessage } from "./harnessTable";
import { HarnessFormulaCopy } from "./HarnessFormulaCopy";
import { HarnessProjectOverview } from "./HarnessProjectOverview";
import { HarnessProjectDeviceManagement } from "./HarnessDeviceManagement";
import { HarnessLocalFolderTree } from "./HarnessLocalFolderTree";
import { HarnessLocalFolderDiscovery, type DiscoveryHandoff } from "./HarnessLocalFolderDiscovery";

type Rank = {column: number; descending: boolean};
type ProjectPreview = { source: Source; rank?: Rank; requestKey: string; value?: unknown; error?: string; taskEnded?: boolean };

function PreviewOrder({value, rank, onChoose}: {value: unknown; rank?: Rank; onChoose: (rank?: Rank) => void}) {
  const columns = (value as {columns?: {name?: string}[]} | null)?.columns;
  if (!Array.isArray(columns) || !columns.length) return null;
  return <label>全表排序 · 显示前 3 行
    <select value={rank ? rank.column + (rank.descending ? "d" : "a") : ""}
      onChange={e => {
        const id = e.target.value;
        onChoose(id ? {column: Number(id.slice(0, -1)), descending: id.endsWith("d")} : undefined);
      }}>
      <option value="">原始顺序</option>
      {columns.slice(0, 8).map((c, i) => <optgroup label={c?.name || "列 " + (i + 1)} key={i}>
        <option value={i + "d"}>{c?.name} · 降序</option>
        <option value={i + "a"}>{c?.name} · 升序</option>
      </optgroup>)}
    </select>
  </label>;
}

export function HarnessProjectFiles({client, project, close, analyze, capabilities, localConnection, accessVersion, onLocalVisit, onAccessChange, onDiscoveryHandoff, capabilityLoading, capabilityError, retryCapabilities, showDevices}: {
  showDevices?: boolean;
  client: HarnessClient; project: Project; close: () => void; analyze: (s: Source) => void; capabilities: HarnessCapabilities;
  onAccessChange: () => void; capabilityLoading: boolean; capabilityError?: string; retryCapabilities: () => void;
  localConnection?: boolean;
  accessVersion: number; onLocalVisit: () => void;
  onDiscoveryHandoff?: (value: DiscoveryHandoff) => void;
}) {
  const path = "/projects/" + pathId(project.id);
  const [pane, setPane] = useState<"data" | "devices">(showDevices ? "devices" : "data");
  const [visitedDevices, setVisitedDevices] = useState(!!showDevices);
  const [sources, setSources] = useState<Source[]>([]);
  const [sourceLoading, setSourceLoading] = useState(true);
  const lookupId = useId();
  const [candidates, setCandidates] = useState<Source[]>();
  const [details, setDetails] = useState("");
  const [formula, setFormula] = useState<string>();
  const [overview, setOverview] = useState<string>();
  const [table, setTable] = useState<ProjectPreview>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  const [pending, setPending] = useState<ProjectUpload>();
  const [uploadNotice, setUploadNotice] = useState("");
  useEffect(() => {
    const ctrl = new AbortController();
    void client.get<Page<Source>>(path + "/sources", ctrl.signal).then(v => setSources(v.items))
      .catch(e => { if (!ctrl.signal.aborted) setError(String(e)); })
      .finally(() => { if (!ctrl.signal.aborted) setSourceLoading(false); });
    return () => ctrl.abort();
  }, [client, path]);
  async function run(work?: () => Promise<unknown>) {
    setBusy(true); setError("");
    try { await work?.(); await refreshSources(); }
    catch (e) { setError(String(e)); } finally { setBusy(false); }
  }
  async function refreshSources() {
    setSources((await client.get<Page<Source>>(path + "/sources")).items);
  }
  async function preview(source: Source, requestKey: string = key(), rank?: Rank) {
    setBusy(true); setDetails(""); setError("");
    setTable({ source, requestKey });
    try {
      const value = await loadTablePreview(client, path + "/sources/" + pathId(source.id), {
        revision: source.revision, requestKey, rank,
      });
      setTable({ source, requestKey, rank, value });
    } catch (problem) {
      setTable({ source, requestKey, rank, error: tablePreviewMessage(problem),
        taskEnded: problem instanceof TablePreviewError && problem.taskEnded });
    } finally { setBusy(false); }
  }

  async function submitUpload(uploading: ProjectUpload) {
    setPending(uploading);
    setBusy(true); setError(""); setUploadNotice("");
    try {
      const receipt = await client.uploadProjectFile(project.id, uploading);
      setPending(undefined); setTable(undefined); setDetails("");
      setUploadNotice(receipt ? [
        receipt.outcome === "created" ? "已发布新版本" : "内容相同，未新增版本",
        "回执版本 " + receipt.revision, receipt.replayed ? "已取回原操作回执" : "",
      ].filter(Boolean).join(" · ") : "上传成功。");
    } catch (problem) {
      const conflict = problem instanceof HarnessError && problem.status === 409;
      setError(conflict ? "上传冲突。可重查本次操作；如需覆盖更新后的表，请刷新并确认当前版本，再选择文件。"
        : String(problem));
      return;
    } finally {
      setBusy(false);
    }
    try { await refreshSources(); }
    catch (problem) { setError("已保存上传回执，暂时无法刷新当前版本。" + String(problem)); }
  }
  function upload(source?: Source) {
    return <label className={"dara-project-upload " + (source ? "dara-secondary" : "dara-primary")}
      data-disabled={busy || capabilityLoading}>
      <Upload size={15} aria-hidden="true" /><span>{source ? "上传新版本" : "上传数据表"}</span>
      <input type="file" disabled={busy || capabilityLoading}
      accept=".csv,.tsv,.parquet,.xlsx" onChange={e => {
        const file = e.target.files?.[0]; e.target.value = "";
        if (!file) return;
        // This API currently projects the stable private-upload layout in Source.path.
        const privateUpload = source && (!source.path || /(?:^|[\\/])private-uploads[\\/]/.test(source.path));
        const foreground = source ? capabilities.foregroundVersions && !!privateUpload && !source.awaiting_upload : capabilities.foregroundUploads;
        if (source && foreground && (source.revision === undefined || !Number.isSafeInteger(source.revision) || source.revision < 1)) {
          setError("列表缺少有效版本。请刷新项目数据，核对当前版本后重新选择文件。");
          return;
        }
        void submitUpload({ file, source: source?.id, revision: source?.revision, foreground, request: key() });
      }}/></label>;
  }
  const deviceAvailable = capabilities.workspace_management === 1 || capabilities.table_sync === 1;
  const showData = !deviceAvailable || pane === "data";
  const deviceLabel = capabilities.workspace_management === 1
    ? capabilities.table_sync === 1 ? "设备与同步" : "设备与目录授权"
    : "单表同步";
  return <Dialog title={project.name + " · 项目数据"} close={close} className="dara-harness-settings dara-project-files">
    {deviceAvailable && <nav className="dara-project-view-switch" aria-label="项目数据视图">
      <button type="button" aria-pressed={showData} onClick={() => setPane("data")}>
        <Database size={17} aria-hidden="true" />数据表
      </button>
      <button type="button" aria-pressed={!showData} onClick={() => { setVisitedDevices(true); setPane("devices"); }}>
        <Laptop size={17} aria-hidden="true" />{deviceLabel}
      </button>
    </nav>}
    <div className="dara-harness-settings-body dara-project-data-pane" hidden={!showData}>
    {capabilityLoading && <p role="status">正在读取上传能力…</p>}
    {capabilityError && <div role="status"><p>暂时无法读取扩展能力，仍可使用已有项目入口。</p>
      <button type="button" className="dara-secondary" onClick={retryCapabilities}>重新读取能力</button></div>}
    <section className="dara-project-data-tools" aria-label="项目数据工具">
      <div className="dara-project-data-lead">
        <div><h3>已保存的数据表</h3><p>{capabilities.local_folder_tree !== 1 && capabilities.local_session !== 1 && !capabilityLoading
          ? "普通网页可以上传服务器副本。关联本机目录需连接本机桥。"
          : "上传会保存项目副本，本机原件保持原样。"}</p></div>
        <div className="dara-project-toolbar">{upload()}
          <button type="button" className="dara-secondary" disabled={busy || sourceLoading}
            onClick={() => { void run(); }}>
            <RefreshCw size={15} aria-hidden="true" />刷新项目数据
          </button>
        </div>
      </div>
    <form className="dara-project-inline-form" onSubmit={event => {
      event.preventDefault();
      if (!busy) void run(async () => setCandidates(
        (await client.get<Page<Source>>(path + "/available-sources?q=" + encodeURIComponent(query))).items,
      ));
    }}>
      <label htmlFor={lookupId}>查找已授权的数据源</label>
      <input id={lookupId} maxLength={160} placeholder="输入数据源名称" value={query} onChange={event => setQuery(event.target.value)} />
      <button type="submit" disabled={busy} className="dara-secondary"><Search size={15} aria-hidden="true" />查找数据源</button>
    </form>
    {candidates?.length ? <ul className="dara-project-candidates" aria-label="匹配数据源">{candidates.map(c =>
      <li key={c.path}><span>{c.name || c.path}</span><button type="button" disabled={busy} className="dara-secondary"
        aria-label={"添加 " + (c.name || c.path)} onClick={() => void run(async () => {
          await client.write(path + "/sources", "POST", { path: c.path });
          setCandidates(undefined);
        })}>添加</button></li>)}</ul> : candidates && <p role="status">没有可添加的匹配数据源。</p>}
    </section>
    {capabilities.local_folder_tree === 1 && capabilities.local_session === 1 && <HarnessLocalFolderTree
      key={project.id + "/" + accessVersion + "/" + localConnection} client={client} projectId={project.id}
      connected={localConnection === true} onVisit={onLocalVisit}
      tableOperations={capabilities.local_folder_table_operations === 1} fixedJobs={capabilities.device_fixed_jobs === 1}
      onSourcesChanged={() => { void refreshSources().catch(problem => setError(String(problem))); }} />}
    {capabilities.local_folder_discovery === 1 && <HarnessLocalFolderDiscovery inline
      key={project.id + "/" + accessVersion} client={client} projectId={project.id} connected={localConnection === true}
      evidence={capabilities.local_workspace_snapshots === 1} onHandoff={onDiscoveryHandoff}
      reconciliation={capabilities.order_refund_reconciliation === 1 && capabilities.local_order_refund_intake === 1} />}
    {error && <p role="alert">{error}</p>}
    {uploadNotice && <p role="status">{uploadNotice}</p>}

    {pending && !busy && <div className="dara-harness-row">
      <button type="button" className="dara-secondary" onClick={() => submitUpload(pending)}>重试上传 {pending.file.name}</button>
      <button type="button" className="dara-secondary" onClick={() => setPending(undefined)}>取消重试</button>
    </div>}
    <div className="dara-project-source-list">
    {sources.map(s => <article key={s.id} aria-label={s.name || s.path} className="dara-project-table">
      <div className="dara-project-table-main">
        <FileSpreadsheet size={19} aria-hidden="true" />
        <div><h3>{s.name || s.path}</h3>
          {(s.revision !== undefined || !s.available) && <p>{s.revision !== undefined && "当前版本 " + s.revision}
            {!s.available && (s.revision !== undefined ? " · 暂不可用" : "暂不可用")}</p>}
        </div>
        <div className="dara-project-toolbar">
          <button type="button" className="dara-secondary" disabled={!s.available || busy} onClick={() => void preview(s)}>预览数据表</button>
          <button type="button" className="dara-secondary" disabled={!s.available || busy} onClick={() => analyze(s)}>分析此表</button>
          {capabilities.workbook_formulas === 1 && s.available && s.revision !== undefined && /\.xlsx$/i.test(s.name || s.path) &&
            <button type="button" className="dara-secondary" disabled={busy} aria-expanded={formula === s.id}
              onClick={() => setFormula(formula === s.id ? undefined : s.id)}>填充公式</button>}
        </div>
      </div>
      <details className="dara-project-table-actions"><summary>更多操作</summary><div className="dara-project-toolbar">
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
            onAccessChange();
            setDetails(""); setTable(undefined);
          });
        }}>移除</button></div></details>
      {formula === s.id && s.revision !== undefined && s.available && capabilities.workbook_formulas === 1 &&
        <HarnessFormulaCopy key={s.id + ":" + s.revision} client={client} project={project.id} source={s.id} revision={s.revision}/>}
      {overview === s.id && <HarnessProjectOverview key={s.id} client={client} endpoint={path + "/sources/" + pathId(s.id) + "/overview"}
        onClose={() => setOverview(undefined)} />}</article>)}
    {sourceLoading ? <p role="status">正在读取项目数据…</p>
      : !sources.length && !error && <p className="dara-project-empty">项目中暂无数据表。</p>}
    </div>
    {details && <pre>{details}</pre>}
    {table && <section aria-label={(table.source.name || "数据表") + " · 数据预览"}><h3>{table.source.name || "数据表"}</h3>
      {table.error ? <p role="alert">{table.error} <button type="button" className="dara-chip" disabled={busy}
        onClick={() => void preview(table.source, table.taskEnded ? undefined : table.requestKey, table.rank)}>重试</button></p>
        : table.value === undefined ? <p role="status">正在读取…</p> : <>
          {capabilities.table_input_revisions === 1 && table.source.revision !== undefined && <div className="dara-harness-row">
            <span>预览版本 {table.source.revision}</span>
            <button type="button" className="dara-secondary" disabled={busy} onClick={() => analyze(table.source)}>分析预览版本</button>
          </div>}
          {capabilities.ranked_preview === 1 && table.source.revision !== undefined &&
            <PreviewOrder value={table.value} rank={table.rank} onChoose={rank => void preview(table.source, key(), rank)}/>}
          <PreviewTable value={table.value} />
        </>}
    </section>}
    </div>
    {deviceAvailable && visitedDevices && <div className="dara-harness-settings-body dara-project-device-pane" hidden={showData}>
      <HarnessProjectDeviceManagement client={client} projectId={project.id} sources={sources}
        management={capabilities.workspace_management === 1} bridge={capabilities.local_device_bridge === 1} localConnection={localConnection}
        sync={capabilities.table_sync === 1} onChange={onAccessChange} />
    </div>}
  </Dialog>;
}
