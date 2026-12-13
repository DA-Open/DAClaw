import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { Dialog } from "./components";
import { HarnessError, key, pathId, type HarnessClient, type Page, type Source } from "./harnessClient";

type Operation = "bind" | "sync" | "job";
type Form = {
  path: string; source_id: string; operation: Operation; conversation_id?: string; column?: string;
};
type FileInfo = { sha256: string; size_bytes: number; columns: string[] };
type Check = { sha256: string; size_bytes: number; revision: number; approval: string; sequence?: number; total_rows?: number; group_count?: number };
type Review = { form: Form; check: Check; key: string };
type Choice = { id: string; title?: string };
type Job = { reply_id: string; status: string; verified: boolean; published: boolean; available: boolean; output_revision?: number };

const labels: Record<Operation, string> = { bind: "绑定项目表", sync: "单次同步", job: "列频数统计" };
const terminals = new Set(["succeeded", "failed", "cancelled"]);
const size = new Intl.NumberFormat("zh-CN");

export function HarnessLocalFixedJob({ client, projectId, filePath, fixedJobsEnabled, onSourcesChanged }: {
  client: HarnessClient;
  projectId: string;
  filePath: string;
  fixedJobsEnabled: boolean;
  onSourcesChanged?: () => void;
}) {
  const [open, setOpen] = useState(false);
  return <>
    <button type="button" className="dara-secondary" onClick={() => setOpen(true)}>本机 CSV 同步与统计</button>
    {open && <Dialog title="本机 CSV 同步与统计" className="dara-harness-settings" close={() => setOpen(false)}>
      <CsvActions key={projectId + ":" + filePath} client={client} projectId={projectId} filePath={filePath}
        fixedJobsEnabled={fixedJobsEnabled} onSourcesChanged={onSourcesChanged} />
    </Dialog>}
  </>;
}

function CsvActions({ client, projectId, filePath, fixedJobsEnabled, onSourcesChanged }: {
  client: HarnessClient; projectId: string; filePath: string; fixedJobsEnabled: boolean; onSourcesChanged?: () => void;
}) {
  const project = "/projects/" + pathId(projectId);
  const route = project + "/local-folder/table-operations/";
  const [sources, setSources] = useState<Source[]>();
  const [conversations, setConversations] = useState<Choice[]>([]);
  const [file, setFile] = useState<FileInfo>();
  const [source, setSource] = useState("");
  const [conversation, setConversation] = useState("");
  const [column, setColumn] = useState("");
  const [review, setReview] = useState<Review>();
  const [pending, setPending] = useState<Review>();
  const [job, setJob] = useState<Job>();
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const [issue, setIssue] = useState("");
  const [message, setMessage] = useState("");
  const active = useRef<AbortController>(undefined);

  useEffect(() => {
    const abort = new AbortController();
    const load = async () => {
      const [data, info, threads] = await Promise.all([
        client.get<Page<Source>>(project + "/sources", abort.signal),
        client.write<FileInfo>(route + "file", "POST", { path: filePath }, undefined, abort.signal),
        fixedJobsEnabled ? client.get<Page<Choice>>("/conversations?project_id=" + pathId(projectId), abort.signal)
          : Promise.resolve({ items: [] }),
      ]);
      if (abort.signal.aborted) return;
      setSources(data.items.filter(item => item.available && item.revision != null &&
        (item.name || item.path).toLowerCase().endsWith(".csv")));
      setFile(info);
      setConversations(threads.items);
      setColumn(value => info.columns.includes(value) ? value : "");
    };
    void load().catch(problem => {
      if (!abort.signal.aborted) {
        setFile(undefined);
        setIssue(problem instanceof Error ? problem.message : "暂时无法读取此 CSV。");
      }
    });
    return () => abort.abort();
  }, [client, filePath, fixedJobsEnabled, project, projectId, refresh, route]);

  useEffect(() => () => active.current?.abort(), [client, projectId, filePath]);

  function body(plan: Review) {
    return {
      ...plan.form, revision: plan.check.revision, sha256: plan.check.sha256,
      approval: plan.check.approval, sequence: plan.check.sequence, confirm: true,
    };
  }

  useEffect(() => {
    if (!pending || !job || terminals.has(job.status)) return;
    const abort = new AbortController();
    const timer = window.setTimeout(() => {
      void client.write<Job>(route + "status", "POST", body(pending), pending.key, abort.signal)
        .then(next => { if (!abort.signal.aborted) setJob(next); })
        .catch(problem => {
          if (!abort.signal.aborted) {
            setJob(undefined);
            setIssue(problem instanceof Error ? problem.message : "暂未收到最新作业回执。");
          }
        });
    }, 1500);
    return () => { window.clearTimeout(timer); abort.abort(); };
  }, [client, job, pending, route]);

  async function perform(work: (signal: AbortSignal) => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setIssue("");
    const abort = new AbortController();
    active.current?.abort();
    active.current = abort;
    try { await work(abort.signal); }
    catch (problem) {
      if (!abort.signal.aborted) setIssue(problem instanceof Error ? problem.message : "暂时无法取得操作回执。");
    } finally {
      if (!abort.signal.aborted) setBusy(false);
    }
  }

  function prepare(operation: Operation) {
    if (!file || !source) return;
    const form: Form = { path: filePath, source_id: source, operation };
    if (operation === "job") {
      form.conversation_id = conversation;
      form.column = column;
    }
    setMessage("");
    void perform(async signal => {
      const idempotencyKey = key();
      const check = await client.write<Check>(route + "prepare", "POST", form, idempotencyKey, signal);
      if (!signal.aborted) setReview({ form, check, key: idempotencyKey });
    });
  }

  function approve(plan: Review, statusOnly = false) {
    const operation = plan.form.operation;
    setReview(undefined);
    setPending(plan);
    void perform(async signal => {
      try {
        if (operation === "job") {
          const receipt = await client.write<Job>(route + (statusOnly ? "status" : "submit"),
            "POST", body(plan), plan.key, signal);
          if (!signal.aborted) {
            setJob(receipt);
            setMessage("");
            if (receipt.published) onSourcesChanged?.();
          }
        } else {
          const receipt = await client.write<{ revision: number; status?: string; outcome?: string }>(
            route + operation, "POST", body(plan), plan.key, signal);
          if (!signal.aborted) {
            setMessage(operation === "bind"
              ? receipt.status === "active" ? "已绑定。后续每次同步仍需确认。" : "项目表有版本冲突，请先核对原同步授权。"
              : "项目版本 " + receipt.revision + (receipt.outcome === "no_change" ? "，无新版本。" : "，已同步本机确认的版本。"));
            setPending(undefined);
            setRefresh(value => value + 1);
            onSourcesChanged?.();
          }
        }
      } catch (problem) {
        if (!signal.aborted && !statusOnly && problem instanceof HarnessError && [400, 401, 403, 404, 409, 422].includes(problem.status)) {
          setPending(undefined);
          setRefresh(value => value + 1);
        }
        throw problem;
      }
    });
  }

  const picked = sources?.find(item => item.id === source);
  return <div className="dara-harness-settings-body">
    <p>{filePath}</p>
    {issue && <p role="alert">{issue}</p>}
    {message && <p role="status">{message}</p>}
    {!review && !pending && <>
      <p>选择项目中已有的 CSV 进行绑定。单次同步会把本机所选文件的确认版本交给项目服务，不会启动持续监听。</p>
      {sources?.length === 0 && <p>项目中没有可用的 CSV，请先在项目数据上传一张表。</p>}
      <label>项目 CSV <select value={source} disabled={busy || !file} onChange={event => setSource(event.target.value)}>
        <option value="">选择项目表</option>
        {sources?.map(item => <option key={item.id} value={item.id}>
          {item.name || "项目 CSV"} · 版本 {item.revision}
        </option>)}
      </select></label>
      <div className="dara-harness-row">
        <button type="button" className="dara-secondary" disabled={busy || !file || !picked}
          onClick={() => prepare("bind")}>核对绑定</button>
        <button type="button" className="dara-secondary" disabled={busy || !file || !picked}
          onClick={() => prepare("sync")}>核对单次同步</button>
      </div>
      {fixedJobsEnabled && <section aria-label="列频数统计">
        <p>统计在本机运行，由 Worker 用项目的同一 CSV 版本独立核验。通过后才发布结果。</p>
        {file && !file.columns.length && <p>统计需要不超过 1 MiB、列名唯一的 UTF-8 CSV。</p>}
        {!conversations.length && <p>请先在本项目建立一个会话。</p>}
        <label>原项目会话 <select value={conversation} disabled={busy} onChange={event => setConversation(event.target.value)}>
          <option value="">选择会话</option>
          {conversations.map(item => <option key={item.id} value={item.id}>{item.title || "项目会话"}</option>)}
        </select></label>
        <label>统计列 <select value={column} disabled={busy} onChange={event => setColumn(event.target.value)}>
          <option value="">选择 CSV 列</option>
          {file?.columns.map(name => <option key={name} value={name}>{name}</option>)}
        </select></label>
        <button type="button" className="dara-secondary" disabled={busy || !picked || !conversation || !column}
          onClick={() => prepare("job")}>核对统计作业</button>
      </section>}
      <button type="button" className="dara-secondary" disabled={busy}
        onClick={() => { setIssue(""); setRefresh(value => value + 1); }}>刷新本机和项目版本</button>
    </>}
    {review && <section aria-label="确认本机操作">
      <h4>{labels[review.form.operation]}</h4>
      <p>{picked?.name || "项目 CSV"} · 项目版本 {review.check.revision} · 本机 {size.format(review.check.size_bytes)} 字节</p>
      <p>本机内容摘要 <code title={review.check.sha256}>{review.check.sha256.slice(0, 12)}</code></p>
      {review.form.operation === "bind" && <p>只登记本机相对文件对应的项目来源，本步不会上传 CSV。</p>}
      {review.form.operation === "sync" && <p>只同步已确认的这一个本机 CSV 版本。</p>}
      {review.form.operation === "job" && <p>列 {review.form.column} · {review.check.total_rows} 行 · {review.check.group_count} 组</p>}
      <div className="dara-harness-row">
        <button type="button" className="dara-primary" disabled={busy} onClick={() => approve(review)}>
          确认{labels[review.form.operation]}
        </button>
        <button type="button" className="dara-secondary" disabled={busy} onClick={() => setReview(undefined)}>返回核对</button>
      </div>
    </section>}
    {pending && <>
      {!job && !busy && <div className="dara-harness-row">
        <button type="button" className="dara-secondary" onClick={() => approve(pending)}>用原操作重试</button>
        {pending.form.operation === "job" && <button type="button" className="dara-secondary"
          onClick={() => approve(pending, true)}>查询原作业回执</button>}
      </div>}
      {busy && <p role="status">正在核对操作回执…</p>}
      {job && <>
        <p role="status">{job.verified
          ? job.published ? job.available ? "统计已核验并发布。" : "统计通过核验，当前结果不可打开。" : "统计已核验，尚未发布。"
          : terminals.has(job.status) ? "作业已结束，未通过核验。" : "作业已提交，等待独立核验。"}</p>
        <Link to={"/chat/" + pathId(pending.form.conversation_id!) + "?message=" + pathId(job.reply_id)}>打开原会话结果</Link>
        {terminals.has(job.status) && <button type="button" className="dara-secondary" onClick={() => {
          setJob(undefined);
          setPending(undefined);
          setIssue("");
          setRefresh(value => value + 1);
          onSourcesChanged?.();
        }}>返回本机 CSV</button>}
      </>}
    </>}
  </div>;
}

