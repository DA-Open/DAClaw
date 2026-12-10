import { useEffect, useState } from "react";
import { HarnessError, pathId, type HarnessClient } from "./harnessClient";

type Decision = {
  task_id: string; summary: string; rationale?: string; can_mark_missed_alert: boolean;
  feedback_version: number; feedback_reason?: string | null;
};
type Digest = {
  enabled: boolean; model_silent: Decision[];
  suppressed: { task_id: string; suppressed_by: string }[];
};
const suppression: Record<string, string> = {
  quiet_hours: "处于免打扰时段", subscription_silent: "已设置静默投递",
  dedup: "重复提醒已合并", superseded: "已有更新的提醒",
};

export function HarnessSilentDigest({ client, id }: { client: HarnessClient; id: string }) {
  const base = "/subscriptions/" + pathId(id);
  const [digest, setDigest] = useState<Digest>();
  const [reload, setReload] = useState(0);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    void client.get<Digest>(base + "/silent-digest", abort.signal)
      .then(value => { if (!abort.signal.aborted) setDigest(value); })
      .catch(problem => { if (!abort.signal.aborted) setError(String(problem)); });
    return () => abort.abort();
  }, [base, client, reload]);

  async function mark(row: Decision) {
    setSaving(true);
    setError("");
    try {
      const edit = row.feedback_reason === "missed_alert" ? { clear_feedback: true }
        : { label: "not_useful", feedback_reason: "missed_alert" };
      await client.write(base + "/decisions/" + pathId(row.task_id) + "/label", "POST",
        { ...edit, expected_feedback_version: row.feedback_version });
    } catch (problem) {
      setError(problem instanceof HarnessError && problem.status === 409
        ? "这条反馈已在其他页面更新，请核对最新状态。" : String(problem));
    } finally {
      setDigest(undefined);
      setReload(v => v + 1);
      setSaving(false);
    }
  }
  return <section className="dara-watch-history" aria-label="本周静默摘要">
    <h4>本周静默摘要</h4>
    {error && <p role="alert">{error} <button type="button" className="dara-secondary"
      onClick={() => { setError(""); setReload(v => v + 1); }}>刷新摘要</button></p>}
    {!digest && !error && <p role="status">正在读取…</p>}
    {digest && (!digest.enabled ? <p>当前部署未开启静默摘要。</p> : <>
      {digest.model_silent.map(row => <article key={row.task_id}>
        <p>{row.summary}</p>{row.rationale && <p>{row.rationale}</p>}
        {row.can_mark_missed_alert && <button type="button" className="dara-secondary" disabled={saving}
          onClick={() => void mark(row)}>{row.feedback_reason === "missed_alert" ? "撤销漏报标记" : "这次应该提醒我"}</button>}
      </article>)}
      {digest.suppressed.map(row => <p key={row.task_id}>{suppression[row.suppressed_by] ?? "投递策略暂缓了提醒"}</p>)}
      {!digest.model_silent.length && !digest.suppressed.length && <p>本周暂无静默记录。</p>}
    </>)}
  </section>;
}
