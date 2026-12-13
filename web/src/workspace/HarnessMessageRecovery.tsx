import { useCallback, useEffect, useRef, useState } from "react";
import { Dialog } from "./components";
import { PreviewTable } from "./HarnessArtifacts";
import { LocalReportExport } from "./HarnessLocalReportExport";
import { LocalCsvExport } from "./HarnessLocalCsvExport";
import { ReportInputUpdates } from "./HarnessReportInputUpdates";
import { convPath, HarnessError, pathId, type HarnessClient, type Message, type Source } from "./harnessClient";
import "./harness-message-recovery.css";

type Verdict = { verified: boolean | null; published: boolean | null; available: boolean | null };
type Sync = { last_synced_revision: number; current_revision: number; at_last_sync: boolean; local_file_current: null };
export type FixedJob = Verdict & {
  recipe: string; column?: string; source_id?: string; revision: number; sha256: string;
  output_source_id: string | null; output_revision: number | null; total_rows?: number; group_count?: number; sync?: Sync;
};
type Input = { source_id: string | null; used_revision: number | null; current_revision: number | null; still_current: boolean | null };
type Stage = {
  attempts: { task_id: string; status: string; lease_attempts: number; initial: boolean | null }[];
  current_task_id: string | null; attempt_history_complete: boolean; inputs: Input[]; output: Verdict;
};
type DeviceReceipt = {
  operation_id: string; kind: string; status: string; receipt_outcome: string | null; receipt_recorded: boolean;
  deadline?: string; local_file_current: null;
};
type Recovery = Stage & {
  message_id: string; reply_id: string; status: string; next_action: string; report_updates_available?: true;
  workflow?: { phase: string; previous_message_id: string | null; transform: Stage; analysis: Stage | null };
  workspace?: { kind: string; status?: string; alias?: string }; fixed_job?: FixedJob; device_operation?: DeviceReceipt;
};
type ExportSource = { artifact_id: string; format: string; sha256: string; size_bytes: number; row_count?: number };
type ExportStatus = {
  export_id: string; message_id: string; operation?: string; status: string;
  sha256?: string; base_sha256?: string; suggestion_sha256?: string; original_changed?: boolean;
  receipt: { outcome: string; sha256: string | null; reported_at: string } | null;
};
type RecoveryMessage = Message & {
  fixed_job?: FixedJob; workspace_snapshot?: unknown; device_operation_id?: string; device_operation?: { operation_id?: string };
};
type Props = {
  client: HarnessClient; conversationId: string; message: RecoveryMessage; projectId?: string;
  canRecover: boolean; canExport: boolean; canRevise: boolean; canFixedJobs: boolean;
  canLocalCsv?: boolean;
  canLocalReport?: boolean;
  onSelectSource?: (sourceId: string, revision: number) => void; accessVersion?: string | number;
};

const operationPattern = /^export_[a-f0-9]{32}$/;
const stateLabels: Record<string, string> = {
  queued: "排队", running: "执行中", waiting: "等待", cancelling: "正在取消", cancelled: "已取消",
  failed: "失败", succeeded: "成功", unavailable: "不可用", unknown: "未知", transform_running: "正在整理",
  analysis_running: "正在分析", transforming: "正在整理", analyzing: "正在分析", transform_failed: "整理失败",
  analysis_failed: "分析失败", upstream_transform_failed: "整理失败，分析未开始",
  waiting_local: "等待设备", revoked: "已撤权", expired: "已过期", submitted: "已提交",
  prepared: "待设备确认", approved: "设备已确认", writing: "设备写入中", written: "已报告写入",
  conflict: "写入冲突", not_written: "确认未写入",
};
const nextActions: Record<string, string> = {
  wait: "等待任务状态更新。",
  continue_on_bound_device: "在已绑定的设备继续处理原问题。",
  open_result: "可在原答复打开结果。",
  review_result_availability: "核对结果目前是否可用。",
  select_current_inputs: "需要重新计算时，请在输入框选取当前版本。",
  review_or_restart: "查看原任务失败详情，或在原入口主动重试。",
  check_device_receipt: "请在原设备核对同一操作回执，先不要重复写入。",
};

function stateLabel(status: string) {
  return stateLabels[status] ?? status;
}

function revision(value: number | null | undefined) {
  return value == null ? "未知或不可读" : "版本 " + value;
}

function readProblem(error: unknown) {
  if (error instanceof HarnessError) {
    if (error.status === 404 || error.status === 403) return "当前查不到记录，可能已撤权、删除或不属于这条消息。";
    if (error.status === 409) return "读取期间状态发生变化，请刷新查询。";
    return error.message;
  }
  return error instanceof Error ? error.message : "读取失败，请稍后重试。";
}

type ReadState<T> = { value?: T; error?: string; status?: number };

function useRead<T>(load: (signal: AbortSignal) => Promise<T>, refresh: number, interval = 0) {
  const [state, setState] = useState<ReadState<T>>({});
  useEffect(() => {
    const abort = new AbortController();
    let timer = 0;
    let pending = false;
    let accessible = true;
    async function read(clear: boolean) {
      pending = true;
      if (clear) setState({});
      try {
        let value: T;
        try {
          value = await load(abort.signal);
        } catch (error) {
          if (abort.signal.aborted || !(error instanceof HarnessError) || error.status !== 409) throw error;
          setState({});
          value = await load(abort.signal);
        }
        if (!abort.signal.aborted) setState({ value });
      } catch (error) {
        const status = error instanceof HarnessError ? error.status : undefined;
        if (!abort.signal.aborted) {
          if (status === 401 || status === 403 || status === 404) accessible = false;
          setState({ error: readProblem(error), status });
        }
      } finally {
        pending = false;
        if (!abort.signal.aborted && interval && accessible) timer = window.setTimeout(() => void read(false), interval);
      }
    }
    function recheck() {
      if (pending || !accessible || document.visibilityState !== "visible") return;
      window.clearTimeout(timer);
      void read(false);
    }
    if (interval) {
      window.addEventListener("focus", recheck);
      document.addEventListener("visibilitychange", recheck);
    }
    void read(true);
    return () => {
      abort.abort();
      window.clearTimeout(timer);
      window.removeEventListener("focus", recheck);
      document.removeEventListener("visibilitychange", recheck);
    };
  }, [load, refresh, interval]);
  return state;
}

function ReadNotice({ error, pending = "正在读取…" }: { error?: string; pending?: string }) {
  return error ? <p role="alert">{error}</p> : <p role="status">{pending}</p>;
}

function VerdictDetails({ output }: { output: Verdict }) {
  const answer = (value: boolean | null, yes: string, no: string) => value == null ? "未知" : value ? yes : no;
  return <dl className="dara-recovery-verdict">
    <div><dt>核验</dt><dd>{answer(output.verified, "已通过", "未核验通过")}</dd></div>
    <div><dt>发布</dt><dd>{answer(output.published, "已发布", "未发布")}</dd></div>
    <div><dt>当前可读</dt><dd>{answer(output.available, "可打开", "不可打开")}</dd></div>
  </dl>;
}

function InputTable({ inputs, names, label }: { inputs: Input[]; names: Record<string, string>; label: string }) {
  return <section className="dara-recovery-section" aria-label={label}>
    <h4>{label}</h4>
    {inputs.length ? <ul className="dara-recovery-list">{inputs.map((input, index) => <li key={index}>
      <strong>{input.source_id && (names[input.source_id] ?? input.source_id) || "来源未标识"}</strong>
      <span>本次用 {revision(input.used_revision)} · 当前 {revision(input.current_revision)}
        {input.still_current === false && " · 已变更"}{input.still_current === true && " · 一致"}</span>
    </li>)}</ul> : <p>没有记录输入版本。</p>}
  </section>;
}

function Attempts({ stage }: { stage: Stage }) {
  const items = [...stage.attempts].sort((a, b) => Number(b.task_id === stage.current_task_id) - Number(a.task_id === stage.current_task_id));
  return <section className="dara-recovery-section" aria-label="任务尝试">
    <h4>任务尝试</h4>
    {items.length ? <ul className="dara-recovery-list">{items.map(item => <li key={item.task_id}>
      <strong>{item.task_id === stage.current_task_id ? "当前任务" : item.initial ? "初次任务" : "历史任务"} · {stateLabel(item.status)}</strong>
      <span><code>{item.task_id}</code> · Worker 领取 {item.lease_attempts} 次</span>
    </li>)}</ul> : <p>暂无任务尝试。</p>}
    {!stage.attempt_history_complete && <p>历史记录可能不完整。</p>}
  </section>;
}

function StageDetails({ stage, label, names, inputLabel }: { stage: Stage; label: string; names: Record<string, string>; inputLabel: string }) {
  return <section className="dara-recovery-section" aria-label={label}>
    <h3>{label}</h3>
    <Attempts stage={stage} />
    <InputTable inputs={stage.inputs} names={names} label={inputLabel} />
    <VerdictDetails output={stage.output} />
  </section>;
}

function ReadOperationForm({ value, onChange, onQuery }: { value: string; onChange: (v: string) => void; onQuery: () => void }) {
  const valid = operationPattern.test(value.trim());
  return <form className="dara-recovery-operation" onSubmit={event => { event.preventDefault(); if (valid) onQuery(); }}>
    <label>设备操作 ID<input value={value} onChange={event => onChange(event.target.value)} placeholder="export_…" spellCheck={false} /></label>
    <button className="dara-secondary" type="submit" disabled={!valid}>查询原操作</button>
  </form>;
}

function ReceiptDetails({ status, kind, recorded }: { status: string; kind?: string; recorded: boolean }) {
  return <>
    <p><strong>{kind === "save_revision" ? "保存修订版" : "导出结果"}</strong> · {stateLabel(status)}</p>
    {status === "unknown" || status === "writing" ? <p>请在原设备核对同一操作回执，先不要重复写入。</p> :
      recorded && <p>已记录设备回执。本机文件当前是否仍存在或被修改，网页无法确认。</p>}
  </>;
}

function RecoveryReceipt({ client, path, id }: { client: HarnessClient; path: string; id: string }) {
  const [refresh, setRefresh] = useState(0);
  const load = useCallback((signal: AbortSignal) => client.get<Recovery>(path + "?device_operation_id=" + pathId(id), signal), [client, path, id]);
  const state = useRead(load, refresh, 10000);
  const receipt = state.value?.device_operation;
  return <section className="dara-recovery-section" aria-label="设备回执">
    <h4>设备回执</h4><p><code>{id}</code></p>
    <button className="dara-chip" type="button" onClick={() => setRefresh(n => n + 1)}>重查同一回执</button>
    {receipt ? <ReceiptDetails status={receipt.status} kind={receipt.kind} recorded={receipt.receipt_recorded} /> :
      state.value ? <p>尚未取得回执。请在原设备核对，避免重复写入。</p> : <>
        <ReadNotice error={state.error} pending="正在查询原设备回执…" />
        {(state.status === 404 || state.status === 403) && <p>回执状态未知。请回原设备核对同一操作。</p>}
      </>}
  </section>;
}

function RecoveryPanel({ client, conversationId, message, projectId, canExport, canRevise, knownId, onSelectSource }: Props & { knownId?: string }) {
  const path = convPath(conversationId) + "/messages/" + pathId(message.id) + "/recovery";
  const [refresh, setRefresh] = useState(0);
  const [id, setId] = useState(knownId ?? "");
  const [queried, setQueried] = useState(knownId);
  const load = useCallback((signal: AbortSignal) => client.get<Recovery>(path, signal), [client, path]);
  const state = useRead(load, refresh, 10000);
  const value = state.value;
  const names = Object.fromEntries((message.inputs ?? []).map(input => [input.id, input.name]));
  return <div className="dara-recovery-content">
    <button className="dara-chip" type="button" onClick={() => setRefresh(n => n + 1)}>刷新进度</button>
    {!value ? <ReadNotice error={state.error} /> : <>
      <h3>{stateLabel(value.status)}</h3>
      {nextActions[value.next_action] && <p>{nextActions[value.next_action]}</p>}
      <p className="dara-recovery-muted">本页只读取记录。重试任务、重选数据或写入文件需回原入口操作。</p>
      <Attempts stage={value} />
      <InputTable inputs={value.inputs} names={names} label="原消息的直接输入" />
      {value.workflow && <>
        <StageDetails stage={value.workflow.transform} label="整理阶段（DE）" names={names} inputLabel="整理阶段的原始输入" />
        {value.workflow.analysis ? <StageDetails stage={value.workflow.analysis} label="分析阶段（DA）" names={names} inputLabel="分析阶段的直接输入" /> :
          <p>分析阶段尚未开始。</p>}
        {value.workflow.previous_message_id && <p><a href={"/chat/" + pathId(conversationId) + "?message=" + pathId(value.workflow.previous_message_id)}>查看上一次流程的消息</a></p>}
      </>}
      <section className="dara-recovery-section" aria-label="结果可用性"><h4>结果可用性</h4><VerdictDetails output={value.output} /></section>
      {value.report_updates_available && <ReportInputUpdates
        client={client} conversation={conversationId} reply={value.reply_id} project={projectId}
        select={projectId && onSelectSource ? async (source, rev, signal) => {
          await currentOutput(client, projectId, source, rev, signal);
          if (!signal.aborted) onSelectSource(source, rev);
        } : undefined} />}
      {value.workspace && <p>{value.workspace.alias ? value.workspace.alias + " · " : ""}
        {value.workspace.status ? stateLabel(value.workspace.status) : "此次资料引用目前可读"}。资料明细见原答复。</p>}
      {value.fixed_job && <FixedSummary job={value.fixed_job} />}
      {projectId && !value.fixed_job && (canExport || canRevise) && <>
        <ReadOperationForm value={id} onChange={setId} onQuery={() => setQueried(id.trim())} />
        {queried && <RecoveryReceipt key={queried} client={client} path={path} id={queried} />}
      </>}
    </>}
  </div>;
}

function DeviceStatus({ client, conversationId, messageId, id }: { client: HarnessClient; conversationId: string; messageId: string; id: string }) {
  const [refresh, setRefresh] = useState(0);
  const load = useCallback(async (signal: AbortSignal) => {
    const value = await client.get<ExportStatus>(convPath(conversationId) + "/device-exports/" + pathId(id), signal);
    if (value.export_id !== id || value.message_id !== messageId) throw new HarnessError(404, "找不到这条回复的设备操作。");
    return value;
  }, [client, conversationId, id, messageId]);
  const state = useRead(load, refresh, 10000);
  const value = state.value;
  return <section aria-label="设备操作状态" className="dara-recovery-section">
    <h4>设备操作状态</h4><p><code>{id}</code></p>
    <button className="dara-chip" type="button" onClick={() => setRefresh(n => n + 1)}>重查同一回执</button>
    {value ? <>
      <ReceiptDetails status={value.status} kind={value.operation} recorded={value.receipt != null} />
      {value.original_changed === false && <p>本次操作未改动原稿。</p>}
      {value.base_sha256 && <p>原稿摘要 <code>{value.base_sha256}</code></p>}
      {value.suggestion_sha256 && <p>修订建议摘要 <code>{value.suggestion_sha256}</code></p>}
      {value.receipt?.sha256 && <p>实际写入摘要 <code>{value.receipt.sha256}</code></p>}
    </> : <>
      <ReadNotice error={state.error} pending="正在查询原设备回执…" />
      {(state.status === 404 || state.status === 403) && <p>回执状态未知。请回原设备核对同一操作。</p>}
    </>}
  </section>;
}

function DeviceSources({ client, conversationId, messageId, projectId, canLocalCsv, canLocalReport }: {
  client: HarnessClient; conversationId: string; messageId: string; projectId?: string;
  canLocalCsv?: boolean; canLocalReport?: boolean;
}) {
  const [refresh, setRefresh] = useState(0);
  const load = useCallback((signal: AbortSignal) => client.get<{ items: ExportSource[] }>(
    convPath(conversationId) + "/messages/" + pathId(messageId) + "/device-export-sources", signal), [client, conversationId, messageId]);
  const state = useRead(load, refresh, 10000);
  return <section aria-label="可导出的已核验来源" className="dara-recovery-section">
    <h3>可导出的已核验来源</h3>
    <button className="dara-chip" type="button" onClick={() => setRefresh(n => n + 1)}>刷新来源</button>
    {state.value ? state.value.items.length ? <ul className="dara-recovery-list">{state.value.items.map(item => <li key={item.artifact_id}>
      <strong>{item.format.toUpperCase()} · {item.size_bytes.toLocaleString()} 字节</strong>
      {item.row_count != null && <span>{item.format === "csv" ? "数据行（不含表头）" : "核验文本行数"} {item.row_count.toLocaleString()}</span>}
      <span>产物 ID <code>{item.artifact_id}</code></span><span>写入表示摘要 <code>{item.sha256}</code></span>
      {projectId && canLocalReport && item.format === "txt" && <LocalReportExport client={client} projectId={projectId}
        conversationId={conversationId} messageId={messageId} artifactId={item.artifact_id} />}
      {projectId && canLocalCsv && item.format === "csv" && <LocalCsvExport client={client} project={projectId}
        conversation={conversationId} message={messageId} artifact={item.artifact_id} sha256={item.sha256} />}
    </li>)}</ul> : <p>这条答复目前没有可导出的来源。</p> : <ReadNotice error={state.error} />}
  </section>;
}

function DevicePanel({ client, conversationId, message, projectId, canExport, canRevise, canLocalCsv, canLocalReport, knownId }: Props & { knownId?: string }) {
  const [id, setId] = useState(knownId ?? "");
  const [queried, setQueried] = useState(knownId);
  return <div className="dara-recovery-content">
    <p>核对、确认和写入都在原设备完成。</p>
    {canExport && message.status === "succeeded" && <DeviceSources client={client} conversationId={conversationId}
      messageId={message.id} projectId={projectId} canLocalCsv={canLocalCsv} canLocalReport={canLocalReport} />}
    {canExport && !canLocalCsv && <p>CSV 或较大结果可在配对设备使用 <code>export init</code> 与 <code>export prepare</code> 核对和另存。</p>}
    {canRevise && <p>保存修订版请在设备使用 <code>revision propose</code> 选择原稿并发起建议，用 <code>revision prepare</code> 预览后确认另存。</p>}
    <p>原会话 <code>{conversationId}</code> · 原回复 <code>{message.id}</code></p>
    <ReadOperationForm value={id} onChange={setId} onQuery={() => setQueried(id.trim())} />
    {queried && <DeviceStatus key={queried} client={client} conversationId={conversationId} messageId={message.id} id={queried} />}
  </div>;
}

function FixedSummary({ job }: { job: FixedJob }) {
  return <section className="dara-recovery-section" aria-label="本机列频数作业">
    <h4>本机列频数作业</h4>
    <p>{job.column && "列 " + job.column + " · "}原表 {revision(job.revision)}
      {job.total_rows !== undefined && " · " + job.total_rows + " 行"}
      {job.group_count !== undefined && " · " + job.group_count + " 组"}</p>
    <VerdictDetails output={job} />
    {job.published && <p>原发布输出 {revision(job.output_revision)}{job.available === false && "，目前不可打开。"}</p>}
    {job.sync && <p>最近同步 {revision(job.sync.last_synced_revision)} · 项目当前 {revision(job.sync.current_revision)}
      {!job.sync.at_last_sync && " · 项目源已变化"}。本机文件当前状态未知。</p>}
  </section>;
}

function projectPath(projectId: string) {
  return "/projects/" + pathId(projectId) + "/sources";
}

async function currentOutput(client: HarnessClient, projectId: string, sourceId: string, expectedRevision: number, signal?: AbortSignal) {
  const data = await client.get<{ items: Source[] }>(projectPath(projectId), signal);
  const source = data.items.find(item => item.id === sourceId);
  if (source?.available !== true || source.revision !== expectedRevision) {
    throw new Error("原发布版本现在不可打开。请在项目查看当前版本。");
  }
}

function FixedPreview({ client, projectId, sourceId, expectedRevision }: { client: HarnessClient; projectId: string; sourceId: string; expectedRevision: number }) {
  const [refresh, setRefresh] = useState(0);
  const load = useCallback(async (signal: AbortSignal) => {
    await currentOutput(client, projectId, sourceId, expectedRevision, signal);
    signal.throwIfAborted();
    const admitted = await client.write<{ task_id: string; source_id: string; revision: number }>(
      projectPath(projectId) + "/" + pathId(sourceId) + "/preview", "POST");
    signal.throwIfAborted();
    if (admitted.source_id !== sourceId || admitted.revision !== expectedRevision) {
      throw new Error("项目表在预览时已经换版，原发布版本现在不可打开。");
    }
    for (let check = 0; check < 18; check++) {
      const task = await client.get<{ status: string; result_ref?: string }>(
        "/tasks/" + pathId(admitted.task_id), signal);
      if (task.status === "succeeded" && task.result_ref) {
        const value: unknown = JSON.parse(await client.artifact("/artifacts/" + pathId(task.result_ref)));
        await currentOutput(client, projectId, sourceId, expectedRevision, signal);
        return { value };
      }
      if (task.status === "failed" || task.status === "cancelled" || task.status === "waiting") {
        throw new Error("未能读取发布版本的预览。请核对项目源是否仍可用。");
      }
      await new Promise(resolve => window.setTimeout(resolve, 700));
      signal.throwIfAborted();
    }
    throw new Error("表预览还在运行，可稍后刷新。");
  }, [client, projectId, sourceId, expectedRevision]);
  const state = useRead(load, refresh);
  const [invalid, setInvalid] = useState<string>();
  useEffect(() => {
    if (!state.value || invalid) return;
    const abort = new AbortController();
    let pending = false;
    async function recheck() {
      if (pending || document.visibilityState !== "visible") return;
      pending = true;
      try {
        await currentOutput(client, projectId, sourceId, expectedRevision, abort.signal);
      } catch (error) {
        if (!abort.signal.aborted) setInvalid(readProblem(error));
      } finally {
        pending = false;
      }
    }
    const timer = window.setInterval(() => void recheck(), 10000);
    window.addEventListener("focus", recheck);
    document.addEventListener("visibilitychange", recheck);
    return () => {
      abort.abort();
      window.clearInterval(timer);
      window.removeEventListener("focus", recheck);
      document.removeEventListener("visibilitychange", recheck);
    };
  }, [client, projectId, sourceId, expectedRevision, state.value, invalid]);
  return <div className="dara-recovery-content">
    <p>原发布输出 {revision(expectedRevision)}</p>
    {invalid ? <ReadNotice error={invalid} /> : state.value ? <PreviewTable value={state.value.value} /> :
      <ReadNotice error={state.error} pending="正在读取原发布版本…" />}
    {(state.error || invalid) && <button className="dara-chip" type="button" onClick={() => {
      setInvalid(undefined); setRefresh(n => n + 1);
    }}>重新读取原版本</button>}
  </div>;
}

type FixedLineage = {
  source_id: string; revision: number; recipe?: { id: string };
  nodes: { id: string; name: string; revision?: number; upstream?: string[]; row_count?: number; output?: boolean }[];
};

function FixedLineageView({ client, projectId, sourceId, expectedRevision }: {
  client: HarnessClient; projectId: string; sourceId: string; expectedRevision: number;
}) {
  const [refresh, setRefresh] = useState(0);
  const load = useCallback(async (signal: AbortSignal) => {
    await currentOutput(client, projectId, sourceId, expectedRevision, signal);
    const result = await client.get<FixedLineage>(projectPath(projectId) + "/" + pathId(sourceId) + "/lineage", signal);
    if (result.source_id !== sourceId || result.revision !== expectedRevision) {
      throw new Error("项目表在读取来源时已经换版，原发布版本现在不可打开。");
    }
    return result;
  }, [client, projectId, sourceId, expectedRevision]);
  const state = useRead(load, refresh, 10000);
  const value = state.value;
  return <section aria-label="原版本来源" className="dara-recovery-section">
    {value ? <>
      {value.recipe && <p>配方 <code>{value.recipe.id}</code></p>}
      <ul className="dara-recovery-list">{value.nodes.map(node => <li key={node.id}>
        <strong>{node.name}{node.output && " · 输出"}</strong>
        <span>{node.revision !== undefined && revision(node.revision)}
          {node.row_count !== undefined && " · " + node.row_count + " 行"}
          {node.upstream?.map(upstream => " ← " + (value.nodes.find(item => item.id === upstream)?.name ?? upstream))}</span>
      </li>)}</ul>
    </> : <ReadNotice error={state.error} pending="正在读取原发布版本的来源…" />}
    {state.error && <button className="dara-chip" type="button" onClick={() => setRefresh(n => n + 1)}>重新读取来源</button>}
  </section>;
}

function FixedOutputDialog({ client, projectId, sourceId, expectedRevision, close }: {
  client: HarnessClient; projectId: string; sourceId: string; expectedRevision: number; close: () => void;
}) {
  const [tab, setTab] = useState<"table" | "lineage">("table");
  const data = { client, projectId, sourceId, expectedRevision };
  return <Dialog title="原发布版本预览" className="dara-data-preview dara-operation-dialog" close={close}>
    <div className="dara-recovery-buttons">
      <button className="dara-chip" type="button" aria-pressed={tab === "table"} onClick={() => setTab("table")}>数据预览</button>
      <button className="dara-chip" type="button" aria-pressed={tab === "lineage"} onClick={() => setTab("lineage")}>查看来源</button>
    </div>
    {tab === "table" ? <FixedPreview {...data} /> : <FixedLineageView {...data} />}
  </Dialog>;
}

function MessageControls(props: Props) {
  const { client, conversationId, message, projectId, accessVersion, canRecover, canExport, canRevise, canFixedJobs, onSelectSource } = props;
  const [mode, setMode] = useState<"recovery" | "device" | "preview">();
  const [selectionError, setSelectionError] = useState("");
  const [selecting, setSelecting] = useState(false);
  const choice = useRef<AbortController>(null);
  useEffect(() => () => choice.current?.abort(), []);
  const allowed = message.status !== "unavailable";
  const isAssistant = message.kind === "assistant";
  const canExportReply = canExport && !message.fixed_job && !message.workspace_snapshot;
  const canReviseReply = canRevise && Boolean(message.workspace_snapshot);
  const showDevice = !!projectId && isAssistant && message.status === "succeeded" && (canExportReply || canReviseReply);
  const job = allowed && canFixedJobs && isAssistant ? message.fixed_job : undefined;
  const output = job?.available && projectId && job.output_source_id != null && job.output_revision != null ? job : undefined;
  const existingId = message.device_operation_id ?? message.device_operation?.operation_id;
  const knownId = existingId && operationPattern.test(existingId) ? existingId : undefined;
  const stamp = [message.version, message.status, accessVersion].join(":");
  const close = () => setMode(undefined);
  const outputId = output?.output_source_id;
  const outputRevision = output?.output_revision;
  async function selectOutput() {
    if (!output || !projectId || outputId == null || outputRevision == null) return;
    const abort = new AbortController();
    choice.current?.abort();
    choice.current = abort;
    setSelectionError("");
    setSelecting(true);
    try {
      await currentOutput(client, projectId, outputId, outputRevision, abort.signal);
      if (!abort.signal.aborted) onSelectSource?.(outputId, outputRevision);
    } catch (error) {
      if (!abort.signal.aborted) setSelectionError(readProblem(error));
    } finally {
      if (!abort.signal.aborted) setSelecting(false);
    }
  }
  return <>
    {job && <FixedSummary job={job} />}
    <div className="dara-recovery-buttons">
      {canRecover && allowed && message.kind !== "reminder" && <button className="dara-secondary" type="button" onClick={() => setMode("recovery")}>查看进度与依据</button>}
      {showDevice && <button className="dara-secondary" type="button" onClick={() => setMode("device")}>设备导出与修订</button>}
      {output && <button className="dara-secondary" type="button" onClick={() => setMode("preview")}>打开原发布版本</button>}
      {output && onSelectSource && <button className="dara-secondary" type="button" disabled={selecting} onClick={() => void selectOutput()}>使用派生表继续分析</button>}
      {output && onSelectSource && <p>需要另存核验 CSV 时，可先使用派生表生成已核验的分析结果。</p>}
      {selectionError && <p role="alert">{selectionError}</p>}
    </div>
    {mode === "recovery" && canRecover && allowed && <Dialog title="进度与依据" className="dara-data-preview dara-operation-dialog" close={close}>
      <RecoveryPanel key={stamp} {...props} conversationId={conversationId} knownId={knownId}
        onSelectSource={onSelectSource ? (source, revision) => {
          close();
          onSelectSource(source, revision);
        } : undefined} />
    </Dialog>}
    {mode === "device" && showDevice && <Dialog title="设备导出与修订" className="dara-data-preview dara-operation-dialog" close={close}>
      <DevicePanel key={stamp} {...props} canExport={canExportReply} canRevise={canReviseReply} knownId={knownId} />
    </Dialog>}
    {mode === "preview" && output && projectId && outputId != null && outputRevision != null &&
      <FixedOutputDialog key={stamp} client={client} projectId={projectId} sourceId={outputId} expectedRevision={outputRevision} close={close} />}
  </>;
}

export function HarnessMessageRecovery(props: Props) {
  return <MessageControls key={JSON.stringify([props.conversationId, props.message.id, props.accessVersion, props.message.status === "unavailable"])} {...props} />;
}
