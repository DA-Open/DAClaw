import { useEffect, useRef, useState } from "react";
import { ChevronDown, RefreshCw } from "lucide-react";
import { Dialog } from "./components";
import { HarnessError, pathId, type HarnessClient } from "./harnessClient";

type Task = {
  status: string; version: number; goal: string; wait_condition?: string; cancel_requested: boolean;
  error?: {message: string}; usage: {total_tokens: number}; capability_ref: string;
  pending_approvals: {action_id: string; tool: string; request_hash: string; args_ref?: string}[];
  unsettled_actions: {action_id: string; tool: string; needs_manual_confirmation: boolean; reconciliation_ref?: string}[];
};
const statuses: Record<string, string> = {
  queued: "已排队", running: "正在执行", waiting: "等待下一步", succeeded: "已完成",
  failed: "执行失败", cancelling: "正在取消", cancelled: "已停止",
};
const waits: Record<string, string> = {
  input: "等待补充输入", approval: "等待你审批", dependency: "等待上游任务完成", reconciliation: "需要核对外部操作",
};
type Step = { type: string; t: number; to?: string; tool?: string };
function stepTitle(step: Step) {
  switch (step.type) {
    case "task_created": return "创建任务";
    case "task_status_changed": return statuses[step.to ?? ""] ?? "更新任务状态";
    case "tool_action": return "调用工具 " + (step.tool ?? "");
    case "tool_refused": return "工具请求未执行";
    case "model_call": return "调用模型";
    case "verification_recorded": return "记录结果核验";
    default: return null;
  }
}
const ended = (status: string) => ["succeeded", "failed", "cancelled"].includes(status);

export function HarnessTaskPanel({ client, id, close, failureTitle }: {
  client: HarnessClient; id: string; close: () => void; failureTitle?: string;
}) {
  const [task, setTask] = useState<Task>();
  const [details, setDetails] = useState<{request: string; text: string}>();
  const [feedback, setFeedback] = useState("");
  const inFlight = useRef(false);
  const [steps, setSteps] = useState<Step[]>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const path = "/tasks/" + pathId(id);
  useEffect(() => {
    if (busy) return;
    const ctrl = new AbortController();
    let timer: number | undefined;
    async function read() {
      try {
        const fresh = await client.get<Task>(path, ctrl.signal);
        if (ctrl.signal.aborted) return;
        setTask(fresh);
        if (!ended(fresh.status) || fresh.unsettled_actions.length) timer = window.setTimeout(read, 3500);
      } catch (e) {
        if (!ctrl.signal.aborted) {
          setError(failureTitle ? "暂时无法读取任务详情，请稍后再试。" : String(e));
          setTask(undefined); setDetails(undefined); setSteps(undefined);
        }
      }
    }
    void read();
    return () => { ctrl.abort(); window.clearTimeout(timer); };
  }, [busy, client, failureTitle, path, refresh]);
  async function act(operation: () => Promise<unknown>, success = "") {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true); setError(""); setFeedback("");
    try {
      await operation();
      setFeedback(success);
    } catch (problem) {
      setError(problem instanceof HarnessError && problem.status === 409
        ? "任务状态已变化，已重新读取。请核对最新信息后再操作。"
        : failureTitle ? "暂时无法完成此操作，请稍后再试。" : String(problem));
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }
  return <Dialog title="任务详情" close={close} className="dara-harness-settings dara-task-panel"><div className="dara-harness-settings-body">
    {error && <p role="alert">{error}</p>}
    {feedback && <p role="status">{feedback}</p>}
    {!task && !error && <p role="status">正在读取任务…</p>}
    {task && <><div className="dara-panel-line dara-task-heading"><h3>{task.goal}</h3>
      <p role="status" className="dara-task-status" data-state={task.status}>{task.cancel_requested && !ended(task.status)
      ? "已请求取消，等待任务停止" : waits[task.wait_condition ?? ""] ?? statuses[task.status] ?? task.status}</p></div>
      {failureTitle ? task.status === "failed" && <p>{failureTitle}</p> : task.error && <p>{task.error.message}</p>}
      {task.pending_approvals.map(a => <article key={a.action_id}><h3>待审批 · {a.tool}</h3>
        {a.args_ref && <button type="button" className="dara-secondary" disabled={busy} onClick={() => void act(async () =>
          setDetails({request: a.request_hash, text: await client.artifact("/artifacts/" + pathId(a.args_ref!))}))}>查看请求参数</button>}
        {details?.request === a.request_hash && <pre>{details.text}</pre>}
        {(["approve","reject"] as const).map(decision => <button key={decision} type="button" disabled={busy} className="dara-secondary" onClick={() => {
          if (window.confirm((decision === "approve" ? "允许" : "拒绝") + "执行 " + a.tool + "？"))
            void act(() => client.write(path + "/approvals/" + pathId(a.action_id), "POST", {decision, request_hash: a.request_hash}),
              decision === "approve" ? "已记录允许，后续执行结果以任务状态为准。" : "已记录拒绝。");
        }}>{decision === "approve" ? "允许" : "拒绝"}</button>)}</article>)}
      {task.unsettled_actions.filter(a => a.needs_manual_confirmation).map(a => <article key={a.action_id}><h3>核对外部操作 · {a.tool}</h3><p>请在外部应用中核对操作结果，再登记实际情况。</p>
        {(["happened","not_happened"] as const).map(outcome => <button key={outcome} type="button" className="dara-secondary" disabled={busy || !a.reconciliation_ref} onClick={() => {
          if (a.reconciliation_ref && window.confirm("确认按已核对的结果登记？"))
            void act(() => client.write(path + "/actions/" + pathId(a.action_id) + "/resolve", "POST",
              {outcome, reconciliation_ref: a.reconciliation_ref}), "已登记核对结果。");
        }}>{outcome === "happened" ? "确认已发生" : "确认未发生"}</button>)}</article>)}
      {task.status === "waiting" && task.wait_condition === "input" && <div className="dara-harness-row"><button className="dara-secondary" disabled={busy} onClick={() => void act(() => client.write(path + "/resume", "POST", {expected_version: task.version, input_refs: []}))}>用现有输入继续</button>
        <button type="button" className="dara-secondary" onClick={close}>返回对话，选择新表发起新一轮</button></div>}
    </>}
    <div className="dara-panel-line dara-task-actions">
      <button className="dara-secondary" disabled={busy} onClick={() => { setError(""); setRefresh(n => n + 1); }}>
        <RefreshCw size={14}/>刷新任务状态</button>
      {task && !ended(task.status) && <button className="dara-secondary dara-task-cancel" disabled={busy || task.cancel_requested} onClick={() => {
        if (window.confirm("取消这个任务？")) void act(() => client.write(path + "/cancel", "POST", {reason: "用户取消"}));
      }}>取消任务</button>}
      {task && <button className="dara-secondary" disabled={busy} aria-expanded={!!steps} onClick={() => {
        if (steps) setSteps(undefined);
        else void act(async () => setSteps((await client.get<{steps: Step[]}>(path + "/trace")).steps));
      }}>{steps ? "收起执行记录" : "查看执行记录"}<ChevronDown size={15}/></button>}
    </div>
    {task && steps && <section aria-label="执行记录"><ol>{steps.map((step, i) => {
      const label = stepTitle(step);
      return label && <li key={i}>{Number.isFinite(step.t) && `${step.t.toFixed(1)} 秒 · `}{label}</li>;
    })}</ol>{!steps.some(stepTitle) && <p>暂无执行记录。</p>}</section>}
  </div></Dialog>;
}
