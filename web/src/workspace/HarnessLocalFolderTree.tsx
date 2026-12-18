import { useCallback, useEffect, useRef, useState } from "react";
import { File, FileText, Folder } from "lucide-react";
import { LocalFolderPlan } from "./HarnessLocalFolderPlan";
import { LocalFolderRecycle } from "./HarnessLocalFolderRecycle";
import { HarnessLocalFolderEditor } from "./HarnessLocalFolderEditor";
import { LocalFolderRecovery } from "./HarnessLocalFolderRecovery";
import { LocalFolderMove } from "./HarnessLocalFolderMove";
import { LocalFolderRevision } from "./HarnessLocalFolderRevision";
import { HarnessLocalFixedJob } from "./HarnessLocalFixedJob";
import { HarnessError, key, type HarnessClient } from "./harnessClient";
import {
  localFolderPage, localFolderPreview, localFolderRenewal, localFolderStatus, renewLocalFolder, revealLocalFolder,
  type LocalFolderEntry, type LocalFolderPage, type LocalFolderPreview, type LocalFolderStatus,
  type RenewalGenerations,
} from "./harnessLocalFolderTreeApi";
import "./harness-local-folder-tree.css";

type Destination = { directory: string; file?: string };
type Pending = "refresh" | "more" | "preview" | "reveal" | "renew";
type View = {
  target: Destination;
  gate?: LocalFolderStatus;
  page?: LocalFolderPage;
  preview?: LocalFolderPreview;
  pending?: Pending;
  message?: string;
  error?: string;
};

const root: Destination = { directory: "" };
type PlanFile = Pick<LocalFolderPreview, "path" | "version" | "size_bytes">;
const unavailable: Record<Exclude<LocalFolderStatus["status"], "available" | "unbound">, string> = {
  disconnected: "本机未连接。请在设置的设备页重新连接后刷新。",
  revoked: "此项目的本机目录授权已撤销。请在设备与目录授权中查看。",
  expired: "此项目的本机目录授权已过期。",
  root_unavailable: "暂时无法读取原文件夹。请确认目录仍在原位置、磁盘已连接后刷新。",
  root_changed: "原文件夹已变化。请核对原目录和项目授权。",
};

function previewError(problem: unknown) {
  if (problem instanceof HarnessError && problem.status === 413) return "该文件超过 64 KiB 预览上限。";
  return "暂时无法预览该文件。请检查它是否已移动、改变，或能否按 UTF-8 文本读取。";
}

function availableGate(gate: LocalFolderStatus, connected: boolean): LocalFolderStatus {
  return !connected && gate.status === "available" ? { ...gate, status: "disconnected" } : gate;
}

function assertPath(expected: string, actual: string) {
  if (expected !== actual) throw new Error("Unexpected local folder response");
}

function entryNote(entry: LocalFolderEntry) {
  if (entry.kind === "directory") return "文件夹";
  if (entry.previewable) return "可预览文本";
  return /\.(txt|md)$/i.test(entry.name) && (entry.size_bytes ?? 0) > 64 * 1024 ? "超出预览上限" : "仅展示";
}

export function HarnessLocalFolderTree({ client, projectId, connected, onVisit, tableOperations, fixedJobs, onSourcesChanged }: {
  client: HarnessClient;
  projectId: string;
  connected: boolean;
  onVisit: () => void;
  tableOperations?: boolean;
  fixedJobs?: boolean;
  onSourcesChanged?: () => void;
}) {
  const [view, setView] = useState<View>({ target: root, pending: "refresh" });
  const [writable, setWritable] = useState(false);
  const [tablePath, setTablePath] = useState<string>();
  const [planFile, setPlanFile] = useState<PlanFile>();
  const [folderCheck, setFolderCheck] = useState(0);
  const current = useRef<AbortController>(undefined);
  const destination = useRef(root);
  const visited = useRef(false);
  const renewal = useRef<{ key: string; generations: RenewalGenerations }>(undefined);
  const begin = useCallback((target: Destination) => {
    current.current?.abort();
    const request = new AbortController();
    current.current = request;
    destination.current = target;
    return request;
  }, []);
  const active = useCallback((request: AbortController) => current.current === request && !request.signal.aborted, []);

  const readGate = useCallback(async (signal: AbortSignal) =>
    availableGate(await localFolderStatus(client, projectId, signal), connected), [client, connected, projectId]);
  const forgetFile = useCallback((file: string) => setTablePath(current => current === file ? undefined : current), []);

  const refresh = useCallback(async (target: Destination, message?: string) => {
    const request = begin(target);
    // Hide previously visible entries and text before any revalidation.
    setView(previous => ({ target, gate: previous.gate, pending: "refresh" }));
    setFolderCheck(value => value + 1);
    let gate: LocalFolderStatus | undefined;
    let page: LocalFolderPage | undefined;
    try {
      gate = await readGate(request.signal);
      if (!active(request)) return;
      if (gate.status !== "available") {
        setTablePath(undefined);
        setView({ target, gate });
        return;
      }
      if (!gate.remote_project) setTablePath(undefined);
      page = await localFolderPage(client, projectId, target.directory, request.signal);
      assertPath(target.directory, page.path);
      if (!active(request)) return;
      if (!page.next_cursor && !page.limited) {
        const { entries } = page;
        setTablePath(selected => selected && entries.some(entry => entry.kind === "file" &&
          (target.directory ? target.directory + "/" + entry.name : entry.name) === selected) ? selected : undefined);
      }
      if (!visited.current) {
        visited.current = true;
        onVisit();
      }
      const preview = target.file ? await localFolderPreview(client, projectId, target.file, request.signal) : undefined;
      if (preview) assertPath(target.file!, preview.path);
      if (active(request)) {
        if (preview) setPlanFile({ path: preview.path, version: preview.version, size_bytes: preview.size_bytes });
        setView({ target, gate, page, preview, message });
      }
    } catch (problem) {
      if (!active(request)) return;
      if (gate?.status === "available") {
        // A failed preview can be a moved file or a revoked project. Keep
        // metadata only when a fresh status check confirms the grant.
        const checked = await readGate(request.signal).catch(() => undefined);
        if (active(request)) {
          if (checked && checked.status !== "available") setTablePath(undefined);
          setView({
            target, gate: checked, page: checked?.status === "available" ? page : undefined,
            error: checked && checked.status !== "available" ? undefined
              : page ? previewError(problem) : "暂时无法读取该目录。请返回上级或刷新。",
          });
        }
      } else {
        if (problem instanceof HarnessError && [401, 403, 404].includes(problem.status)) setTablePath(undefined);
        setView({ target, error: "暂时无法核验本机文件夹，请刷新。" });
      }
    }
  }, [active, begin, client, onVisit, projectId, readGate]);

  useEffect(() => {
    const check = () => void refresh(destination.current);
    check();
    window.addEventListener("focus", check);
    return () => {
      window.removeEventListener("focus", check);
      current.current?.abort();
    };
  }, [refresh]);

  async function previewFile(file: string) {
    setTablePath(undefined);
    const target = { directory: view.target.directory, file };
    const request = begin(target);
    const { gate, page } = view;
    setView({ target, gate, page, pending: "preview" });
    try {
      const preview = await localFolderPreview(client, projectId, file, request.signal);
      assertPath(file, preview.path);
      if (active(request)) {
        setPlanFile({ path: preview.path, version: preview.version, size_bytes: preview.size_bytes });
        setView({ target, gate, page, preview });
      }
    } catch (problem) {
      if (!active(request)) return;
      setView({ target, gate, pending: "preview" });
      const checked = await readGate(request.signal).catch(() => undefined);
      if (active(request)) setView({
        target, gate: checked, page: checked?.status === "available" ? page : undefined,
        error: checked && checked.status !== "available" ? undefined : previewError(problem),
      });
    }
  }

  async function more() {
    const { gate, page, preview, target } = view;
    const cursor = page?.next_cursor;
    if (!page || !cursor) return;
    const request = begin(target);
    setView({ target, gate, page, preview, pending: "more" });
    try {
      const next = await localFolderPage(client, projectId, target.directory, request.signal, cursor);
      assertPath(target.directory, next.path);
      if (active(request)) setView({ target, gate, preview, page: { ...next, entries: [...page.entries, ...next.entries] } });
    } catch (problem) {
      if (active(request)) {
        const changed = problem instanceof HarnessError && problem.status === 409;
        await refresh(target, changed ? "目录已变化，已重新从第一页读取。" : "未能读取下一页，已重新核验目录。");
      }
    }
  }

  async function reveal() {
    const { target, gate, page, preview } = view;
    const request = begin(target);
    setView({ target, gate, page, preview, pending: "reveal" });
    try {
      const result = await revealLocalFolder(client, projectId, request.signal);
      if (!result.opened) throw new Error("Folder was not opened");
      if (active(request)) setView({ target, gate, page, preview, message: "已请求在本机打开文件夹。" });
    } catch {
      if (active(request)) await refresh(target, "暂时无法在本机打开文件夹。");
    }
  }

  async function renew() {
    const { target, gate } = view;
    const request = begin(target);
    setView({ target, gate, pending: "renew" });
    try {
      if (!renewal.current) {
        const generations = await localFolderRenewal(client, projectId, request.signal);
        if (!active(request)) return;
        if (!window.confirm("续期后，当前项目可继续读取原文件夹。确认续期？")) {
          setView({ target, gate });
          return;
        }
        renewal.current = { key: key(), generations };
      }
      await renewLocalFolder(client, projectId, renewal.current.generations, renewal.current.key, request.signal);
      if (active(request)) {
        renewal.current = undefined;
        await refresh(target, "已续期原文件夹的读取授权。");
      }
    } catch (problem) {
      if (active(request)) {
        if (problem instanceof HarnessError && [400, 403, 404, 409].includes(problem.status)) {
          renewal.current = undefined;
          await refresh(target, problem.message);
        } else {
          setView({ target, gate, error: "暂未收到续期回执。请用原操作重试。" });
        }
      }
    }
  }

  if (view.gate?.status === "unbound") return null;
  const status = view.gate?.status;
  const canRead = connected && status === "available";
  // Older on-device bridges exposed the native opener on Windows without a status flag.
  const canReveal = canRead && (view.gate?.can_reveal ?? navigator.platform.startsWith("Win"));
  const parts = view.target.directory ? view.target.directory.split("/") : [];
  const file = view.target.file?.split("/").at(-1);
  const list = canRead ? view.page : undefined;
  const preview = canRead ? view.preview : undefined;
  const loadPath = (directory: string) => {
    setTablePath(undefined);
    void refresh({ directory });
  };
  const canOpenTable = Boolean(tableOperations && view.gate?.remote_project);
  const selectedTable = tableOperations && connected && (!status || status === "available") ? tablePath : undefined;
  const tableReady = canRead && canOpenTable && Boolean(list) && !view.pending;

  return <section aria-label="本机文件夹" className="dara-local-folder-tree">
    <header className="dara-harness-row">
      <h3>本机文件夹</h3>
      <button type="button" className="dara-secondary" onClick={() => void refresh(view.target)}>刷新</button>
      {canReveal && <button type="button" className="dara-secondary" disabled={Boolean(view.pending)}
        onClick={() => void reveal()}>在本机打开文件夹</button>}
      {connected && status === "expired" && view.gate?.can_request_renewal &&
        <button type="button" className="dara-secondary" disabled={Boolean(view.pending)}
          onClick={() => void renew()}>续期原文件夹授权</button>}
    </header>
    {status && status !== "available" && <p role="status">{unavailable[status]}</p>}
    {canRead && <p>{view.gate?.can_request_write
      ? "可预览已授权的原件。写入需要临时授权，并逐次确认。"
      : "可预览已授权的原件。当前不支持写入。"}</p>}
    {canRead && <nav aria-label="文件夹路径" className="dara-local-folder-path">
      <button type="button" className="dara-chip" aria-current={parts.length ? undefined : "location"}
        onClick={() => loadPath("")}>{view.gate?.alias || "根目录"}</button>
      {parts.map((part, index) => {
        const path = parts.slice(0, index + 1).join("/");
        return <button type="button" className="dara-chip" key={path}
          aria-current={index === parts.length - 1 ? "location" : undefined} onClick={() => loadPath(path)}>{part}</button>;
      })}
      {parts.length > 0 && <button type="button" className="dara-chip"
        onClick={() => loadPath(parts.slice(0, -1).join("/"))}>上级</button>}
    </nav>}
    {view.error && <p role="alert">{view.error}</p>}
    {view.pending && <p role="status">{view.pending === "preview" ? "正在读取文件…" : "正在核验本机文件夹…"}</p>}
    {view.message && <p role="status">{view.message}</p>}
    {list && <>
      {list.skipped > 0 && <p>此目录有 {list.skipped} 个条目未展示。</p>}
      {list.limited && <p>此目录超出展示上限，列表可能不完整。</p>}
      {list.entries.length === 0 && <p>{list.skipped || list.limited ? "当前没有可展示的条目。" : "此文件夹为空。"}</p>}
      <ul aria-label="目录条目" className="dara-local-folder-entries">
        {list.entries.map(entry => {
          const path = [...parts, entry.name].join("/");
          const Icon = entry.kind === "directory" ? Folder : entry.previewable ? FileText : File;
          const label = <><Icon size={16} aria-hidden="true" /><span>{entry.name}</span></>;
          const table = canOpenTable && entry.kind === "file" && /\.csv$/i.test(entry.name);
          return <li key={entry.name}>
            {entry.kind === "directory" || entry.previewable ? <button type="button"
              aria-pressed={entry.previewable ? view.target.file === path : undefined}
              onClick={() => entry.kind === "directory" ? loadPath(path) : void previewFile(path)}>{label}</button>
              : table ? <button type="button" aria-label={"操作本机表 " + entry.name} aria-pressed={tablePath === path}
                onClick={() => setTablePath(current => current === path ? undefined : path)}>{label}</button>
              : <span className="dara-local-folder-name">{label}</span>}
            <small>{table ? "可操作 CSV" : entryNote(entry)}{entry.size_bytes === null ? "" : " · " + entry.size_bytes + " 字节"}</small>
          </li>;
        })}
      </ul>
      {list.next_cursor && <button type="button" className="dara-secondary" disabled={Boolean(view.pending)}
        onClick={() => void more()}>下一页</button>}
    </>}
    {selectedTable && <HarnessLocalFixedJob key={selectedTable} client={client} projectId={projectId}
      filePath={selectedTable} fixedJobsEnabled={fixedJobs === true} onSourcesChanged={onSourcesChanged}
      folderCheck={folderCheck} folderReady={tableReady} onFileUnavailable={forgetFile}
      onFolderRetry={() => void refresh(destination.current)} />}
    {canRead && file && <section aria-label="文件预览" className="dara-local-file-preview">
      <header className="dara-harness-row"><h4>{file}</h4><button type="button" className="dara-secondary" onClick={() => {
        const target = { directory: view.target.directory };
        begin(target);
        if (view.page) setView({ target, gate: view.gate, page: view.page });
        else void refresh(target);
      }}>关闭预览</button></header>
      {preview && <><p className="dara-local-file-preview-meta">
        <span>版本 <code title={preview.version} aria-label={"文件版本 " + preview.version}>{preview.version.slice(0, 12)}</code></span>
        <span>{preview.size_bytes} 字节</span>
      </p><pre>{preview.text}</pre></>}
      {planFile && planFile.path === view.target.file && view.gate?.remote_project && <LocalFolderPlan key={planFile.path}
        client={client} project={projectId} file={planFile} checked={Boolean(preview && !view.pending)} />}
    </section>}
    {canRead && view.gate?.can_request_recycle && <LocalFolderRecycle key={projectId + "/" + view.target.directory}
      client={client} project={projectId} writable={writable} entries={(list?.entries ?? []).filter(entry => entry.kind === "file")
        .map(entry => [...parts, entry.name].join("/"))} onChanged={() => void refresh(destination.current)} />}
    {canRead && view.gate?.can_request_write && <HarnessLocalFolderEditor
      client={client} projectId={projectId} directory={view.target.directory} preview={preview}
      selectedFile={view.target.file} checkingPreview={Boolean(view.pending)} onWritableChange={setWritable}
      onApplied={(intent, receipt) => {
        const target = destination.current;
        if ((intent.kind === "replace_text" || intent.kind === "create_text") && receipt.path) {
          void refresh({ directory: receipt.path.split("/").slice(0, -1).join("/"), file: receipt.path });
        } else void refresh(target);
      }} />}
    {canRead && view.gate?.can_request_revision && <LocalFolderRevision client={client} project={projectId} file={preview} writable={writable}
      onApplied={path => void refresh({ directory: path.split("/").slice(0, -1).join("/"), file: path })} />}
    {canRead && view.gate?.can_request_move && <LocalFolderMove client={client} project={projectId}
      directory={view.target.directory} entries={list?.entries ?? []} writable={writable} onMoved={receipt => {
        const current = destination.current;
        if (receipt.path === current.file && receipt.target) {
          void refresh({ directory: receipt.target.split("/").slice(0, -1).join("/"),
            file: /\.(md|txt)$/i.test(receipt.target) ? receipt.target : undefined });
        } else void refresh(current);
      }} />}
    {canRead && view.gate?.can_review_writes && <LocalFolderRecovery client={client} project={projectId}
      onRestored={path => void refresh({ directory: path.split("/").slice(0, -1).join("/"), file: path })} />}
  </section>;
}
