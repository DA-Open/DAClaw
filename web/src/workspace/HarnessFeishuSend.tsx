import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Dialog } from "./components";
import { HarnessError, key, pathId, type HarnessClient } from "./harnessClient";
import { sendPath, type FeishuDraft, type FeishuSend, type SendPage, type useFeishuHistory } from "./feishuChatSendApi";
import "./harness-feishu-send.css";

const labels: Record<FeishuSend["status"], string> = {
  pending_confirmation: "待本人确认", sending: "正在等待飞书回执", succeeded: "飞书已受理", failed: "发送失败",
  unknown: "送达未知", cancelled: "已取消", expired: "预览已过期", revoked: "原授权已失效",
};
const reasons: Readonly<Record<string, string>> = {
  confirmation_expired: "重新核对文案和当前目标后可创建新预览。",
  conversation_changed: "原会话的项目或归档状态已变化。",
  route_changed: "已选机器人或本人私聊已变化，请重新核对目标。",
  authorization_changed: "本次发送前授权发生变化。",
  provider_rejected: "飞书拒绝了本次请求。",
  receipt_unconfirmed: "飞书未返回可核验的回执，请先到飞书核对原私聊。",
};

export function FeishuSendHistory({ history, inspect }: {
  history: ReturnType<typeof useFeishuHistory>;
  inspect: (row: FeishuSend) => void;
}) {
  if (!history.items.length && !history.isOlder && !history.error) return null;
  return <section className="dara-feishu-chat-history" aria-label="飞书发送记录">
    <h3>飞书发送记录</h3>
    {history.error && <p role="status">暂时无法读取发送记录。<button type="button" className="dara-chip" onClick={history.reload}>重查记录</button></p>}
    <ul>{history.items.map(row => <li key={row.id}>
      <span className="dara-feishu-chat-summary"><strong>{labels[row.status]}</strong><span>{row.text}</span></span>
      <button type="button" className="dara-chip" onClick={() => inspect(row)}>
        {row.status === "pending_confirmation" ? "查看发送预览" : "查看发送回执"}
      </button>
    </li>)}</ul>
    {(history.before || history.isOlder) && <div className="dara-harness-row">
      {history.before && <button type="button" className="dara-chip" onClick={history.older}>较早记录</button>}
      {history.isOlder && <button type="button" className="dara-chip" onClick={history.latest}>最新记录</button>}
    </div>}
  </section>;
}

function errorText(problem: unknown) {
  return problem instanceof HarnessError ? problem.message : "暂时无法核对本次操作。";
}

export function FeishuSendDialog({ client, draft, close, onPreview, onChange, openSettings }: {
  client: HarnessClient;
  draft: FeishuDraft;
  close: () => void;
  onPreview: (text: string) => void;
  onChange: () => void;
  openSettings: () => void;
}) {
  const [text, setText] = useState(draft.text);
  const [checked, setChecked] = useState<FeishuSend>();
  const [busy, setBusy] = useState(false);
  const [unconfirmed, setUnconfirmed] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState("");
  const operation = useRef<AbortController>(undefined);
  const record = checked ?? draft.record;
  useEffect(() => () => operation.current?.abort(), [client]);

  async function operate(action: "refresh" | "confirm" | "cancel") {
    if (operation.current || !record) return;
    if (action !== "refresh" && (unconfirmed || record.status !== "pending_confirmation" || !record.confirmation_token)) return;
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(action === "confirm" ? 145000 : 30000)]);
    operation.current = controller;
    setBusy(true);
    setError("");
    try {
      const base = sendPath(record.conversation_id);
      const updated = action === "refresh"
        ? (await client.get<SendPage>(base + "?send_id=" + pathId(record.id), signal)).items[0]
        : await client.write<FeishuSend>(base + "/" + pathId(record.id) + "/" + action, "POST",
          action === "confirm" ? { confirmation_token: record.confirmation_token } : {}, key(), signal);
      if (!updated || updated.id !== record.id || updated.conversation_id !== record.conversation_id) {
        throw new Error("Missing Feishu send receipt");
      }
      if (!controller.signal.aborted) {
        setChecked(updated);
        if (updated.status !== "pending_confirmation") setUnconfirmed(false);
        onChange();
      }
    } catch (problem) {
      if (controller.signal.aborted) return;
      if (problem instanceof HarnessError && [401, 403, 404].includes(problem.status)) {
        setUnavailable(true);
        onChange();
      } else if (action !== "refresh") {
        setUnconfirmed(true);
        setError("未收到原操作回执，请先查询原回执。");
        onChange();
      } else setError(errorText(problem));
    } finally {
      if (!controller.signal.aborted) { operation.current = undefined; setBusy(false); }
    }
  }

  const submitPreview = (event: FormEvent) => {
    event.preventDefault();
    if (!draft.busy && text.trim()) onPreview(text);
  };
  return <Dialog title="发送到飞书" className="dara-feishu-chat-dialog" close={close}>
    {unavailable ? <div className="dara-harness-settings-body"><p role="status">原会话的发送记录已不可用。</p></div>
      : <div className="dara-harness-settings-body">
      {record ? <>
        <dl className="dara-feishu-chat-target"><dt>发送目标</dt>
          <dd>{record.target.bot_name} · {record.target.recipient_label}</dd></dl>
        <h3>完整文案</h3>
        <pre className="dara-feishu-chat-body">{record.text}</pre>
        <p role="status">{labels[record.status]}</p>
        {record.reason && reasons[record.reason] && <p>{reasons[record.reason]}</p>}
        {record.receipt_ref && <p>飞书回执 <code>{record.receipt_ref}</code></p>}
        {record.status === "pending_confirmation" && !unconfirmed && <p>
          核对目标与完整文案后确认发送。可确认至 {new Date(record.expires_at).toLocaleTimeString("zh-CN")}。
        </p>}
      </> : <form className="dara-feishu-chat-form" onSubmit={submitPreview}>
        <label htmlFor="dara-feishu-send-text">发送文案</label>
        <textarea id="dara-feishu-send-text" maxLength={8000} rows={5} value={text} disabled={draft.busy}
          onChange={event => setText(event.target.value)} />
        <footer className="dara-dialog-actions">
          <button type="button" className="dara-secondary" onClick={openSettings}>打开飞书设置</button>
          <button type="submit" className="dara-primary" disabled={draft.busy || !text.trim()}>
            {draft.busy ? "正在核对目标…" : draft.error ? "重新核对预览" : "预览发送"}
          </button>
        </footer>
      </form>}
      {(draft.error || error) && <p role="alert">{error || draft.error}</p>}
      {!record && draft.error && <p>在账号设置中选择「飞书」，核对本人私聊机器人。</p>}
      {record && <div className="dara-dialog-actions">
        {record.status === "pending_confirmation" && record.confirmation_token && !unconfirmed && <>
          <button type="button" className="dara-primary" disabled={busy} onClick={() => void operate("confirm")}>确认发送</button>
          <button type="button" className="dara-secondary" disabled={busy} onClick={() => void operate("cancel")}>取消预览</button>
        </>}
        <button type="button" className="dara-secondary" disabled={busy} onClick={() => void operate("refresh")}>查询原回执</button>
      </div>}
    </div>}
  </Dialog>;
}
