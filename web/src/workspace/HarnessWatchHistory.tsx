import { useEffect, useState } from "react";
import { HarnessError, pathId } from "./harnessClient";
import type { HarnessClient } from "./harnessClient";
import { watchCheckReason } from "./harnessProactive";
import "./harness-watch-history.css";

type Decision = "admit" | "skip" | "defer";
type Entry = { at: string; decision: Decision; reason: string | null };
type LoadState = { kind: "loading" } | { kind: "ready"; items: Entry[] } | { kind: "failed"; unavailable: boolean };

const decisionLabels: Record<Decision, string> = { admit: "已安排", skip: "跳过", defer: "推迟" };
const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "medium" });

function CheckTime({ at }: { at: string }) {
  const time = new Date(at);
  return Number.isFinite(time.getTime())
    ? <time dateTime={time.toISOString()}>{dateFormat.format(time)}</time>
    : <span>时间未知</span>;
}

export function HarnessWatchHistory({ client, subscriptionId, panelId, title }: {
  client: HarnessClient; subscriptionId: string; panelId: string; title: string;
}) {
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const path = "/subscriptions/" + pathId(subscriptionId) + "/decisions?view=summary&limit=12";
    void client.get<{ items: Entry[] }>(path, controller.signal).then(({ items }) => {
      if (!controller.signal.aborted) setState({ kind: "ready", items });
    }).catch(error => {
      if (controller.signal.aborted) return;
      setState({ kind: "failed", unavailable: error instanceof HarnessError && [403, 404].includes(error.status) });
    });
    return () => controller.abort();
  }, [client, subscriptionId, retry]);

  return <section id={panelId} className="dara-watch-history" aria-label={title + "的检查记录"}>
    <h4>检查记录</h4>
    {state.kind === "loading" && <p role="status">正在加载检查记录…</p>}
    {state.kind === "failed" && <div className="dara-watch-history-error">
      <p role="alert">{state.unavailable ? "这项关注的检查记录暂不可用。" : "无法加载检查记录。"}</p>
      {!state.unavailable && <button type="button" className="dara-secondary" onClick={() => {
        setState({ kind: "loading" }); setRetry(value => value + 1);
      }}>重试</button>}
    </div>}
    {state.kind === "ready" && (state.items.length ? <ol>{state.items.map((item, index) => <li key={index}>
      <CheckTime at={item.at} />
      <span className="dara-watch-history-decision">{decisionLabels[item.decision] ?? "状态未知"}</span>
      <span>{watchCheckReason(item.reason) ?? "无可显示原因"}</span>
    </li>)}</ol> : <p>暂无检查记录。</p>)}
  </section>;
}
