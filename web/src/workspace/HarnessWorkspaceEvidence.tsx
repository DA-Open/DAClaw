import { useEffect, useRef, useState } from "react";
import { FolderOpen } from "lucide-react";
import { Dialog } from "./components";
import { HarnessError } from "./harnessClient";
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

export function WorkspaceMessageDetails({ client, conversationId, message, onRefresh }: {
  client: HarnessClient;
  conversationId: string;
  message: WorkspaceMessageFields & { version: number; status?: string };
  onRefresh: (receipt?: WorkspaceWaitReceipt) => void;
}) {
  return <>
    {message.workspace_wait && <WorkspaceWaitDetails key={conversationId + ":" + message.workspace_wait.id}
      client={client} conversationId={conversationId} wait={message.workspace_wait} version={message.version}
      onRefresh={onRefresh} />}
    {message.status === "succeeded" && <WorkspaceSources snapshot={message.workspace_snapshot} fragments={message.workspace_evidence} />}
  </>;
}

function WorkspaceWaitDetails({ client, conversationId, wait, version, onRefresh }: {
  client: HarnessClient;
  conversationId: string;
  wait: WorkspaceWait;
  version: number;
  onRefresh: (receipt?: WorkspaceWaitReceipt) => void;
}) {
  const [checked, setChecked] = useState<{ version: number; wait?: WorkspaceWait }>();
  const [failure, setFailure] = useState("");
  const [busy, setBusy] = useState(false);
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
      }}>在本机继续计划</button> : <details className="dara-workspace-device-guide">
        <summary>在原设备继续</summary>
        <p>在已配对的设备终端运行下列命令。若用非默认配对状态文件，请在子命令前指定 <code>--state &lt;状态文件&gt;</code>。</p>
        <code>{"python -m harness.device_cli resume-wait --wait " + latest.id}</code>
      </details>}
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
