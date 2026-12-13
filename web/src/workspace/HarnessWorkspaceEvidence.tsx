import { useEffect, useRef, useState } from "react";
import { FolderOpen } from "lucide-react";
import { Dialog } from "./components";
import { HarnessError, key, pathId } from "./harnessClient";
import type { HarnessClient } from "./harnessClient";
import { loadWorkspaceBindings } from "./harnessDeviceApi";
import { cancelWorkspaceWait, resumePlannedWorkspaceWait, workspaceWaitStatus } from "./workspaceEvidenceApi";
import type { WorkspaceBinding, WorkspaceCapabilities, WorkspaceMessageFields, WorkspaceSnapshot, WorkspaceWait, WorkspaceWaitReceipt } from "./workspaceEvidenceApi";
import "./harness-workspace-evidence.css";

const time = new Intl.DateTimeFormat("zh-CN", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

function FormatTime({ value }: { value: string }) {
  return <time dateTime={value}>{time.format(new Date(value))}</time>;
}

const bindingLabels = {
  pending: "待确认", active: "已授权", revoked: "已撤权", expired: "已过期",
};

const localPath = (projectId: string) => "/projects/" + pathId(projectId) + "/local-folder/evidence";

const needsReview = (problem: unknown) => problem instanceof HarnessError && [401, 403, 404, 409].includes(problem.status);

function useLocalEvidenceRequest() {
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState("");
  const operation = useRef<AbortController | undefined>(undefined);
  useEffect(() => () => operation.current?.abort(), []);
  async function run(work: (signal: AbortSignal) => Promise<void>) {
    if (operation.current) return;
    const request = new AbortController();
    operation.current = request;
    setBusy(true);
    setFailure("");
    try {
      await work(AbortSignal.any([request.signal, AbortSignal.timeout(45000)]));
    } catch (problem) {
      if (!request.signal.aborted) setFailure(problem instanceof Error ? problem.message : String(problem));
    } finally {
      operation.current = undefined;
      if (!request.signal.aborted) setBusy(false);
    }
  }
  return { busy, failure, run };
}

type PreviewSource = {
  relative_path: string;
  file_sha256: string;
  total_bytes: number;
  required_pages: number | null;
  preview: { line: number; text: string }[];
  approval?: string;
};
type SourcePreview = { items: PreviewSource[]; max_sources: number; max_bytes_per_source: number; max_total_bytes: number; max_total_pages: number };
type EvidenceProps = { client: HarnessClient; projectId: string; conversationId: string };

export function LocalEvidenceComposer({ client, projectId, conversationId, question, suggestedPaths, blocked, onSubmitted }: EvidenceProps & {
  question: string; suggestedPaths?: string[]; blocked: boolean; onSubmitted: () => void;
}) {
  const [opened, setOpened] = useState<{ question: string; requested?: string[] }>();
  const tooLong = Array.from(question.trim()).length > 8000;
  return <div className="dara-workspace-composer">
    <button type="button" className="dara-secondary" disabled={blocked || !question.trim() || tooLong}
      onClick={() => setOpened({ question: question.trim(), requested: suggestedPaths })}>
      {suggestedPaths?.length ? "核对选中的本机资料" : "选本机资料提问"}
    </button>
    {tooLong && suggestedPaths?.length ? <p role="status">问题超过 8000 字，请缩短后再核对资料。</p> : null}
    {opened && <LocalSourcesDialog client={client} projectId={projectId} conversationId={conversationId}
      question={opened.question} requested={opened.requested}
      close={() => setOpened(undefined)} onSubmitted={() => { setOpened(undefined); onSubmitted(); }} />}
  </div>;
}

function LocalSourcesDialog({ client, projectId, conversationId, question, requested, close, onSubmitted }: EvidenceProps & {
  question: string; requested?: string[]; close: () => void; onSubmitted: () => void;
}) {
  const [preview, setPreview] = useState<SourcePreview>();
  const [selected, setSelected] = useState<string[]>([]);
  const [attempt, setAttempt] = useState<string>();
  const [rejected, setRejected] = useState(false);
  const { busy, failure, run } = useLocalEvidenceRequest();
  const target = { conversation_id: conversationId, question };
  const sources = preview?.items.filter(item => selected.includes(item.relative_path)) ?? [];
  const size = sources.reduce((sum, item) => sum + item.total_bytes, 0);
  const pages = sources.reduce((sum, item) => sum + (item.required_pages ?? 0), 0);
  const over = !!preview && (size > preview.max_total_bytes || pages > preview.max_total_pages);
  const missing = preview && requested?.filter(path => !preview.items.some(item => item.approval && item.relative_path === path));

  const search = () => run(async signal => {
    setPreview(undefined);
    setSelected([]);
    setRejected(false);
    setAttempt(undefined);
    const input = requested ? { ...target, requested_paths: requested } : target;
    const result = await client.write<SourcePreview>(localPath(projectId) + "/preview", "POST", input, undefined, signal);
    if (!signal.aborted) {
      const items = requested ? result.items.filter(item => requested.includes(item.relative_path)) : result.items;
      setPreview({ ...result, items });
      if (requested) setSelected(items.filter(item => item.approval).map(item => item.relative_path));
    }
  });
  const submit = () => run(async signal => {
    const request = attempt ?? key();
    setAttempt(request);
    const approved = sources.map(({ relative_path, file_sha256, approval }) => ({ relative_path, file_sha256, approval }));
    try {
      const receipt = await client.write<{ task_id: string; reply_id: string }>(localPath(projectId) + "/submit", "POST",
        { ...target, sources: approved, confirm: true }, request, signal);
      if (!receipt.task_id || !receipt.reply_id) throw new Error("未取得可核对的会话回执。");
      if (!signal.aborted) onSubmitted();
    } catch (problem) {
      if (!signal.aborted && needsReview(problem)) {
        setRejected(true);
        setPreview(undefined);
        setSelected([]);
      }
      throw problem;
    }
  });

  return <Dialog title="选择用于本次提问的本机资料" className="dara-harness-settings" close={() => { if (!busy) close(); }}>
    <div className="dara-harness-settings-body dara-workspace-evidence">
      <p className="dara-workspace-question">{question}</p>
      <p>{requested ? "核对所选文件的当前版本与正文节选。" : "先在本机授权目录内搜索 TXT 或 Markdown。"}
        预览只在本机显示。确认发送后，所选版本的完整文件会交给原会话处理。</p>
      {!attempt || rejected ? <button type="button" className="dara-secondary" disabled={busy} onClick={() => { void search(); }}>
        {requested ? "核对所选文件当前版本" : preview || failure ? "重新搜索本机资料" : "搜索本机资料"}</button> : null}
      {preview && !preview.items.length && <p role="status">在本机搜索范围内未找到匹配的文本资料。可关闭后补充文件名或关键词。</p>}
      {!!missing?.length && <p role="alert">以下资料无法在本次限制内核对：{missing.join("、")}。请返回查找后调整选择。</p>}
      {preview && preview.items.length > 0 && <fieldset className="dara-workspace-local-files" disabled={busy || !!attempt}>
        <legend>最多选择 {preview.max_sources} 份，合计不超过 {preview.max_total_bytes} 字节和 {preview.max_total_pages} 页</legend>
        {preview.items.map(item => <div key={item.relative_path}>
          <label><input type="checkbox" checked={selected.includes(item.relative_path)}
            disabled={Boolean(requested) || !item.approval || !selected.includes(item.relative_path) && selected.length >= preview.max_sources}
            onChange={event => setSelected(previous => event.target.checked ? [...previous, item.relative_path] : previous.filter(path => path !== item.relative_path))} />
            <strong>{item.relative_path}</strong></label>
          <p title={item.file_sha256}>版本 {item.file_sha256.slice(0, 12)} · {item.total_bytes} 字节 · {item.approval ? `${item.required_pages} 页` : "超过单份文件上限"}</p>
          {item.preview.map(line => <pre key={line.line}>第 {line.line} 行 · {line.text}</pre>)}
        </div>)}
      </fieldset>}
      {over && <p role="alert">所选资料超过总字节数或总页数上限，请减少文件。</p>}
      {failure && <p role="alert">{failure}{attempt && !rejected ? " 接收结果待确认，请用原选择重试或在原会话查询。" : ""}</p>}
      {sources.length > 0 && !rejected && <button type="button" className="dara-primary" disabled={busy || over || !!missing?.length}
        onClick={() => { void submit(); }}>{attempt ? "用原批准版本重试" : "确认发送所选完整文件"}</button>}
    </div>
  </Dialog>;
}

type WaitPreview = {
  question: string;
  fragments: { path: string; file_sha256: string; start_line: number; end_line: number; text: string }[];
  approval: string;
};

function LocalWaitDialog({ client, projectId, conversationId, waitId, close, onSubmitted }: EvidenceProps & {
  waitId: string; close: () => void; onSubmitted: (receipt: WorkspaceWaitReceipt) => void;
}) {
  const [preview, setPreview] = useState<WaitPreview>();
  const { busy, failure, run } = useLocalEvidenceRequest();
  const path = localPath(projectId) + "/waits/" + pathId(waitId);
  const target = { conversation_id: conversationId };
  const read = () => run(async signal => {
    setPreview(undefined);
    const result = await client.write<WaitPreview | { receipt: WorkspaceWaitReceipt }>(path + "/preview", "POST", target, undefined, signal);
    if (signal.aborted) return;
    if ("receipt" in result) onSubmitted(result.receipt);
    else setPreview(result);
  });
  const submit = () => run(async signal => {
    if (!preview) return;
    try {
      const receipt = await client.write<WorkspaceWaitReceipt>(path + "/submit", "POST",
        { ...target, approval: preview.approval, confirm: true }, undefined, signal);
      if (!signal.aborted) onSubmitted(receipt);
    } catch (problem) {
      if (!signal.aborted && needsReview(problem)) setPreview(undefined);
      throw problem;
    }
  });
  return <Dialog title="在本机继续原留题" className="dara-harness-settings" close={() => { if (!busy) close(); }}>
    <div className="dara-harness-settings-body dara-workspace-evidence">
      <p>按原问题在已授权目录中定位少量文字。请核对摘录，确认后原会话才会继续。</p>
      <button type="button" className="dara-secondary" disabled={busy} onClick={() => { void read(); }}>
        {preview || failure ? "重新检查原留题和摘录" : "预览本机摘录"}</button>
      {preview && <>
        <p className="dara-workspace-question">{preview.question}</p>
        <div className="dara-workspace-local-files">{preview.fragments.map((item, index) => <div key={index}>
          <strong>{item.path}</strong>
          <p title={item.file_sha256}>版本 {item.file_sha256.slice(0, 12)} · 第 {item.start_line}–{item.end_line} 行</p>
          <pre>{item.text}</pre>
        </div>)}</div>
        <button type="button" className="dara-primary" disabled={busy} onClick={() => { void submit(); }}>确认提交这些摘录</button>
      </>}
      {failure && <p role="alert">{failure}</p>}
    </div>
  </Dialog>;
}

export function WorkspaceComposer({ client, projectId, conversationId, capabilities, selection, onSelect, blocked }: {
  client: HarnessClient;
  projectId: string;
  conversationId?: string;
  capabilities: WorkspaceCapabilities;
  selection?: WorkspaceBinding;
  onSelect: (binding?: WorkspaceBinding) => void;
  blocked?: boolean;
}) {
  const [show, setShow] = useState(false);
  const enabled = capabilities.workspace_wait === 1;
  const guide = capabilities.workspace_evidence === 1 || capabilities.workspace_pages === 1;
  if (!enabled && !guide) return null;
  return <div className="dara-workspace-composer">
    {enabled && selection && <>
      <span><FolderOpen size={14} aria-hidden="true" /> 给「{selection.alias}」留题</span>
      <button type="button" className="dara-secondary" onClick={() => onSelect()}>取消选择</button>
    </>}
    <button type="button" className="dara-secondary" onClick={() => setShow(true)}>
      {enabled ? selection ? "更换目录" : "本机目录留题" : "本机资料使用方法"}
    </button>
    {show && <WorkspaceBindingDialog key={projectId + ":" + (conversationId ?? "draft")} client={client} projectId={projectId}
      conversationId={conversationId} capabilities={capabilities} selectedId={selection?.id} blocked={blocked}
      close={() => setShow(false)} choose={binding => { onSelect(binding); setShow(false); }} />}
  </div>;
}

function WorkspaceBindingDialog({ client, projectId, conversationId, capabilities, selectedId, blocked, close, choose }: {
  client: HarnessClient;
  projectId: string;
  conversationId?: string;
  capabilities: WorkspaceCapabilities;
  selectedId?: string;
  blocked?: boolean;
  close: () => void;
  choose: (binding: WorkspaceBinding) => void;
}) {
  const [state, setState] = useState<{ client: HarnessClient; reload: number; items?: WorkspaceBinding[]; failure?: string }>();
  const [reload, setReload] = useState(0);
  const [checkedId, setCheckedId] = useState(selectedId ?? "");
  const enabled = capabilities.workspace_wait === 1;
  const needsBindings = enabled || capabilities.workspace_management === 1;
  useEffect(() => {
    const abort = new AbortController();
    if (needsBindings) {
      void loadWorkspaceBindings(client, projectId, abort.signal).then(({ items }) => {
        if (!abort.signal.aborted) setState({ client, reload, items });
      }).catch(problem => {
        if (abort.signal.aborted) return;
        const failure = problem instanceof HarnessError && [401, 403, 404].includes(problem.status)
          ? "无法查找此项目的目录。请核对账号、项目权限或部署能力后重试。" : String(problem);
        setState({ client, reload, failure });
      });
    }
    return () => abort.abort();
  }, [client, projectId, reload, needsBindings]);

  const { items: bindings, failure } = state?.client === client && state.reload === reload ? state : {};
  const binding = bindings?.find(item => item.id === checkedId && item.status === "active");
  return <Dialog title={enabled ? "为本机目录留题" : "本机资料使用方法"} className="dara-harness-settings" close={close}>
    <div className="dara-harness-settings-body dara-workspace-evidence">
      {enabled && <p>留题发到原项目会话。设备上的用户须确认问题及要提交的摘录，之后才会开始处理。</p>}
      {enabled && blocked && <p role="status">请先移除已选附件、表格、引用或技能，再选目录发送独立文本。</p>}
      {needsBindings && <>
        {failure ? <div><p role="alert">{failure}</p>
          <button type="button" className="dara-secondary" onClick={() => setReload(value => value + 1)}>重新查询目录</button>
        </div> : !bindings ? <p role="status">正在读取项目目录…</p> : bindings.length ? <>
          <fieldset className="dara-workspace-binding-options">
            <legend>选择已确认的目录</legend>
            {bindings.map(item => <label key={item.id}>
              <input type="radio" name="workspace-binding" checked={checkedId === item.id && item.status === "active"}
                onChange={() => setCheckedId(item.id)} disabled={item.status !== "active" || enabled && blocked} />
              <span><strong>{item.alias}</strong> · {bindingLabels[item.status]} · 截止 <FormatTime value={item.expires_at} /></span>
            </label>)}
          </fieldset>
          {!bindings.some(item => item.status === "active") && <p>请在项目设备管理中确认目录授权后再试。</p>}
          {enabled && <button type="button" className="dara-primary" disabled={!binding || blocked}
            onClick={() => { if (binding) choose(binding); }}>使用此目录</button>}
        </> : <p>该项目暂无设备目录。先配对设备、在设备上选目录，并在项目中确认。</p>}
      </>}
      {(capabilities.workspace_evidence === 1 || capabilities.workspace_pages === 1) &&
        <DeviceGuide capabilities={capabilities} conversationId={conversationId} bindingId={binding?.id} />}
    </div>
  </Dialog>;
}

function DeviceGuide({ capabilities, conversationId, bindingId }: {
  capabilities: WorkspaceCapabilities;
  conversationId?: string;
  bindingId?: string;
}) {
  if (!conversationId) return <p>先在项目中发送一条消息并打开会话，即可查看带原会话 ID 的设备命令。</p>;
  const target = " --conversation " + conversationId + " --binding " + (bindingId ?? "<已确认目录的授权 ID>");
  const paged = capabilities.workspace_pages === 1;
  return <details className="dara-workspace-device-guide" open={!bindingId && capabilities.workspace_wait !== 1 ? true : undefined}>
    <summary>在设备上直接发起读取</summary>
    <p>在已有配对的设备终端运行。若配对状态不在默认位置，在子命令前加上 <code>--state &lt;状态文件&gt;</code>。
      设备会要求确认本次上传的资料，处理结果会回到此会话。</p>
    {!bindingId && <p>请将命令里的目录授权 ID 换成设备上已确认的绑定 ID。</p>}
    <p>原会话 ID <code>{conversationId}</code></p>
    <ul>
      {capabilities.workspace_evidence === 1 && <li>提交相关摘录 <code>{"python -m harness.device_cli ask" + target}</code></li>}
      {paged && <>
        <li>先查看可选文件 <code>{"python -m harness.device_cli workspace list" + target}</code></li>
        <li>明确选定一份文件后提问 <code>{"python -m harness.device_cli workspace ask-long" + target + " --file <相对文件名>"}</code></li>
      </>}
      {paged && capabilities.workspace_multi_source === 1 && <li>在设备上选多份资料后提问
        <code>{"python -m harness.device_cli workspace ask-many" + target}</code></li>}
    </ul>
  </details>;
}

const waitLabels = {
  waiting_local: "等待设备确认", submitted: "设备已提交到原会话",
  cancelled: "已取消留题", expired: "留题已过期", revoked: "目录授权已失效",
};

export function WorkspaceMessageDetails({ client, conversationId, message, localProject, onRefresh }: {
  client: HarnessClient;
  conversationId: string;
  message: WorkspaceMessageFields & { version: number; status?: string };
  localProject?: string;
  onRefresh: (receipt?: WorkspaceWaitReceipt) => void;
}) {
  return <>
    {message.workspace_wait && <WorkspaceWaitDetails key={conversationId + ":" + message.workspace_wait.id}
      client={client} conversationId={conversationId} wait={message.workspace_wait} version={message.version} localProject={localProject}
      onRefresh={onRefresh} />}
    {message.status === "succeeded" && <WorkspaceSources snapshot={message.workspace_snapshot} fragments={message.workspace_evidence} />}
  </>;
}

function WorkspaceWaitDetails({ client, conversationId, wait, version, localProject, onRefresh }: {
  client: HarnessClient;
  conversationId: string;
  wait: WorkspaceWait;
  version: number;
  localProject?: string;
  onRefresh: (receipt?: WorkspaceWaitReceipt) => void;
}) {
  const [checked, setChecked] = useState<{ version: number; wait?: WorkspaceWait }>();
  const [failure, setFailure] = useState("");
  const [busy, setBusy] = useState(false);
  const [localOpen, setLocalOpen] = useState(false);
  const operation = useRef<AbortController | null>(null);
  useEffect(() => () => { operation.current?.abort(); }, [client, conversationId, wait.id]);

  const latest = checked?.version === version ? checked.wait : wait;
  async function read(cancel = false, continuePlan = false) {
    if (operation.current && !operation.current.signal.aborted) return;
    const abort = new AbortController();
    operation.current = abort;
    setBusy(true);
    setFailure("");
    try {
      let receipt: WorkspaceWaitReceipt;
      if (continuePlan && latest?.planned) {
        receipt = await resumePlannedWorkspaceWait(client, latest, abort.signal);
      } else if (cancel) {
        try {
          receipt = await cancelWorkspaceWait(client, conversationId, wait.id);
        } catch (problem) {
          if (!(problem instanceof HarnessError) || problem.status !== 409 || abort.signal.aborted) throw problem;
          receipt = await workspaceWaitStatus(client, conversationId, wait.id, abort.signal);
        }
      } else {
        receipt = await workspaceWaitStatus(client, conversationId, wait.id, abort.signal);
      }
      if (!abort.signal.aborted) {
        setChecked({ version, wait: receipt.workspace_wait });
        onRefresh(receipt);
      }
    } catch (problem) {
      if (abort.signal.aborted) return;
      if (problem instanceof HarnessError && [401, 403, 404].includes(problem.status)) {
        setChecked({ version });
        setFailure("暂时无法查看这条留题。请核对会话访问权限或当前部署能力。");
        onRefresh();
      } else {
        const message = continuePlan ? "未继续原计划。 " : cancel ? "取消结果待确认，请查询原留题。 " : "暂时无法刷新留题状态。 ";
        setFailure(message + (problem instanceof Error ? problem.message : String(problem)));
      }
    } finally {
      if (operation.current === abort) {
        operation.current = null;
        if (!abort.signal.aborted) setBusy(false);
      }
    }
  }

  return <section className="dara-workspace-wait" aria-label="本机留题进度">
    {latest && <p role="status"><strong>{waitLabels[latest.status]}</strong> · {latest.alias}</p>}
    {latest?.status === "waiting_local" && <>
      <p>当前任务尚未创建。请在绑定的设备上确认问题和要提交的摘录。此留题截止 <FormatTime value={latest.expires_at} />。</p>
      {latest.planned ? <button type="button" className="dara-primary" disabled={busy} onClick={() => {
        if (window.confirm("读取同一版本的计划文件，并将内容交给原会话处理？")) void read(false, true);
      }}>在本机继续计划</button> : <>
      {localProject && <button type="button" className="dara-primary" disabled={busy} onClick={() => setLocalOpen(true)}>在本机继续留题</button>}
      {localOpen && localProject && <LocalWaitDialog client={client} projectId={localProject} conversationId={conversationId}
        waitId={latest.id} close={() => setLocalOpen(false)} onSubmitted={receipt => {
          setLocalOpen(false);
          setChecked({ version, wait: receipt.workspace_wait });
          onRefresh(receipt);
        }} />}
      <details className="dara-workspace-device-guide">
        <summary>在原设备继续</summary>
        <p>在已配对的设备终端运行下列命令。若用非默认配对状态文件，请在子命令前指定 <code>--state &lt;状态文件&gt;</code>。</p>
        <code>{"python -m harness.device_cli resume-wait --wait " + latest.id}</code>
      </details></>}
    </>}
    {failure && <p role="alert">{failure}</p>}
    {(!latest || latest.status === "waiting_local") && <div className="dara-harness-row">
      <button type="button" className="dara-secondary" disabled={busy} onClick={() => { void read(); }}>查询状态</button>
      {latest?.status === "waiting_local" && <button type="button" className="dara-secondary" disabled={busy}
        onClick={() => { void read(true); }}>取消留题</button>}
    </div>}
  </section>;
}

function WorkspaceSources({ snapshot, fragments }: {
  snapshot?: WorkspaceSnapshot;
  fragments?: WorkspaceMessageFields["workspace_evidence"];
}) {
  if (!snapshot && !fragments?.length) return null;
  const sources = snapshot ? ("sources" in snapshot ? snapshot.sources : [snapshot]) : [];
  return <details className="dara-workspace-sources">
    <summary>资料出处{sources.length ? " · " + sources.length + " 份" : ""}</summary>
    {snapshot && <p>已确认资料的有效期至 <FormatTime value={snapshot.expires_at} />。下方列出本次实际读取的字节区间。</p>}
    <ul>
      {sources.map(source => <li key={source.snapshot_id}>
        <strong>{source.relative_path}</strong>
        <p>版本 SHA-256 <code>{source.file_sha256}</code></p>
        <p>文件共 {source.total_bytes} 字节。{source.page_ranges?.length
          ? "实际已读区间 " + source.page_ranges.map(([start, end]) => "[" + start + ", " + end + ")").join("、")
          : "暂无已读页记录。"}</p>
      </li>)}
      {fragments?.map(({ path, file_sha256, start_line, end_line }, index) => <li key={path + ":" + file_sha256 + ":" + index}>
        <strong>{path}</strong>
        <p>版本 SHA-256 <code>{file_sha256}</code></p>
        <p>本次提交摘录 · 第 {start_line}{end_line === start_line ? "" : "–" + end_line} 行</p>
      </li>)}
    </ul>
  </details>;
}
