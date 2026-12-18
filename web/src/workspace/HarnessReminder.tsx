import { useEffect, useState } from "react";
import { Dialog } from "./components";
import { Link } from "react-router-dom";
import { convPath, pathId } from "./harnessClient";
import type { HarnessClient, Message } from "./harnessClient";
import { feishuDeliveryLabel } from "./harnessProactive";

type ReminderSource = { title: string; url: string };

type Detail = {
  kind?: string; url?: string; status?: string;
  task_id?: string; sources?: ReminderSource[];
  decision?: { rationale?: string; summary?: string; draft?: { title?: string; body?: string } }; card?: Record<string, unknown>;
  data_version?: string;
  overview?: { project_id: string; tables: { rows: number; columns: number; missing_cells: number }[] };
  feedback?: { feedback_reason?: string; backfill_label?: string; feedback_version?: number };
};
const reasons = {
  irrelevant: "和我无关", bad_timing: "时机不合适", duplicate: "内容重复", too_frequent: "提醒过多", stale_fact: "信息已过时",
};

function reminderUrl(url: string) {
  try {
    const target = new URL(url);
    if (["https:", "http:"].includes(target.protocol) && !target.username && !target.password) return target.href;
  } catch {
    // Keep the recommendation readable even if its saved URL is invalid.
  }
  return undefined;
}

function ReminderSourceLink({ title, url }: ReminderSource) {
  const href = reminderUrl(url);
  return href ? <a className="dara-reminder-source-link" href={href} target="_blank" rel="noopener noreferrer">
    {title} <span aria-hidden="true">↗</span>
  </a> : title;
}

function ScheduledSummary({ summary, sources }: { summary?: string; sources: ReminderSource[] }) {
  const remaining = new Set(sources);
  const paragraphs = (summary?.split(/\r?\n[ \t]*\r?\n/) ?? []).map(paragraph => {
    const [heading, ...description] = paragraph.split(/\r?\n/);
    const title = heading.trim().replace(/^(?:[•*-]\s+|\d+[.)、]\s*)/, "");
    const matches = sources.filter(source => source.title.trim() === title);
    const [source] = matches;
    if (matches.length !== 1 || !remaining.delete(source)) return { paragraph };
    return { paragraph, source, description: description.join("\n") };
  });

  return <div className="dara-reminder-summary">
    {paragraphs.map(({ paragraph, source, description }, index) => <p key={index}>
      {source ? <><ReminderSourceLink {...source} />{description && "\n" + description}</> : paragraph}
    </p>)}
    {remaining.size > 0 && <ul aria-label="推荐来源">
      {[...remaining].map(source => <li key={source.url}><ReminderSourceLink {...source} /></li>)}
    </ul>}
  </div>;
}

export function HarnessReminder({ client, conversation, message, close, reply }: {
  client: HarnessClient; conversation: string; message: Message; close: () => void; reply: () => void;
}) {
  const [detail, setDetail] = useState<Detail>();
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const path = convPath(conversation) + "/reminders/" + pathId(message.id);

  useEffect(() => {
    const abort = new AbortController();
    void client.get<Detail>(path, abort.signal).then(value => {
      setDetail(value);
      setReason(value.feedback?.feedback_reason ?? "");
    }).catch(problem => { if (!abort.signal.aborted) setError(String(problem)); });
    return () => abort.abort();
  }, [client, path]);

  async function feedback(data: object) {
    setBusy(true);
    setError("");
    try {
      await client.write(path + "/feedback", "POST", { ...data, expected_feedback_version: detail?.feedback?.feedback_version ?? 0 });
      const value = await client.get<Detail>(path);
      setDetail(value);
      setReason(value.feedback?.feedback_reason ?? "");
    } catch (problem) {
      setError(String(problem));
      try { setDetail(await client.get<Detail>(path)); } catch { setDetail(undefined); }
    } finally { setBusy(false); }
  }

  const draft = detail?.decision?.draft;
  const title = draft?.title || message.notice?.topic;
  const summary = draft?.body || detail?.decision?.rationale || detail?.decision?.summary || message.notice?.summary || message.notice?.title;
  const scheduled = detail?.kind === "scheduled_task" || message.notice?.kind === "scheduled_task";
  const withInboxFeedback = !scheduled && detail?.kind !== "web_change";

  return <Dialog title="提醒详情" close={close} className="dara-harness-settings dara-reminder-dialog">
    <div className="dara-harness-settings-body">
      {detail ? <>
        {title && <h3>{title}</h3>}
        {scheduled ? <ScheduledSummary summary={summary} sources={detail.sources ?? []} /> :
          summary && <p className="dara-reminder-summary-text">{summary}</p>}
        {detail.kind === "web_change" && detail.url && <ReminderSourceLink url={detail.url} title="查看网页" />}
        {message.notice?.delivery?.channel === "feishu" && <p>{feishuDeliveryLabel(message.notice.delivery.status)}</p>}
        {detail.status === "handled" && <p>这条提醒已处理。</p>}
        {detail.status === "ignored" && <p>这条提醒已忽略。</p>}
        {detail.overview && <section aria-label="数据概览核验">
          {detail.data_version && <p>已核验版本 {detail.data_version}</p>}
          <ul>{detail.overview.tables.map((row, index) => <li key={index}>
            {row.rows} 行 · {row.columns} 个字段 · {row.missing_cells} 个空值
          </li>)}</ul>
          <Link to={"/projects/" + pathId(detail.overview.project_id)} onClick={close}>查看项目数据</Link>
        </section>}
        {detail.card && <details><summary>查看提醒数据</summary><pre>{JSON.stringify(detail.card, null, 2)}</pre></details>}
        {detail.feedback?.backfill_label && <p>已反馈：{detail.feedback.backfill_label === "useful" ? "有用" : "没有帮助"}
          {detail.feedback.feedback_reason ? ` · ${reasons[detail.feedback.feedback_reason as keyof typeof reasons] ?? detail.feedback.feedback_reason}` : ""}</p>}
        <div className="dara-harness-row">
          <button type="button" className="dara-primary" onClick={reply}>在 Dara 中追问</button>
          {scheduled && detail.task_id && <Link to={"/scheduled?task=" + pathId(detail.task_id)} onClick={close}>管理定时任务</Link>}
          {withInboxFeedback && ["pending", "read"].includes(detail.status ?? "") && <>
            <button type="button" className="dara-secondary" disabled={busy} onClick={() => void feedback({ status: "handled" })}>标为已处理</button>
            <button type="button" className="dara-secondary" disabled={busy} onClick={() => void feedback({ status: "ignored" })}>忽略这条提醒</button>
          </>}
          {withInboxFeedback && <button type="button" className="dara-secondary" disabled={busy} onClick={() => { void feedback({ label: "useful" }); }}>有用</button>}
          {detail.feedback?.backfill_label && <button type="button" className="dara-secondary" disabled={busy}
            onClick={() => { void feedback({ clear_feedback: true }); }}>清除反馈</button>}
        </div>
        {withInboxFeedback && <div className="dara-reminder-feedback"><label>没有帮助的原因<select value={reason} onChange={event => setReason(event.target.value)}>
          <option value="">选择原因</option>{Object.entries(reasons).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
        </select></label>
        <button type="button" className="dara-secondary" disabled={!reason || busy}
          onClick={() => { void feedback({ label: "not_useful", feedback_reason: reason }); }}>提交负反馈</button></div>}
      </> : !error && <p>正在读取提醒…</p>}
      {error && <p role="alert">{error}</p>}
    </div>
  </Dialog>;
}
