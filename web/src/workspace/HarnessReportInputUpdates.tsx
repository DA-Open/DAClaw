import { useCallback, useEffect, useRef, useState } from "react";
import { convPath, HarnessError, pathId, type HarnessClient } from "./harnessClient";

type Change = { source_id: string; name: string; used_revision: number; current_revision: number };
type LocalState = "unchecked" | "unavailable" | "same" | "changed";
type TrackedSource = { source_id: string; name: string; revision: number };
type Review = {
  status: "current" | "unavailable" | "paused" | "seen" | "changed";
  sources: TrackedSource[];
  paused: boolean; watch_paused: boolean; fingerprint: string | null; changes: Change[];
};

export function ReportInputUpdates({ client, conversation, reply, project, select }: {
  client: HarnessClient; conversation: string; reply: string; project?: string;
  select?: (source: string, revision: number, signal: AbortSignal) => Promise<void>;
}) {
  const [review, setReview] = useState<Review>();
  const [pending, setPending] = useState(false);
  const [local, setLocal] = useState<Record<string, LocalState>>();
  const [localIssue, setLocalIssue] = useState(false);
  const [issue, setIssue] = useState("");
  const request = useRef<AbortController>(null);
  const path = convPath(conversation) + "/messages/" + pathId(reply) + "/report-updates";

  const refresh = useCallback(async (control?: { paused: boolean } | { seen_fingerprint: string }) => {
    request.current?.abort();
    const abort = new AbortController();
    request.current = abort;
    setPending(true);
    setIssue("");
    setLocal(undefined);
    setLocalIssue(false);
    try {
      const value = control
        ? await client.write<Review>(path, "PATCH", control, undefined, abort.signal)
        : await client.get<Review>(path, abort.signal);
      if (!abort.signal.aborted) setReview(value);
    } catch (error) {
      if (abort.signal.aborted) return;
      setReview(undefined);
      setIssue(error instanceof HarnessError ? error.message : "暂时无法核对项目输入。");
    } finally {
      if (!abort.signal.aborted) setPending(false);
    }
  }, [client, path]);

  useEffect(() => {
    void refresh();
    return () => request.current?.abort();
  }, [refresh]);

  async function choose(change: Change) {
    if (!select || pending) return;
    request.current?.abort();
    const abort = new AbortController();
    request.current = abort;
    setPending(true);
    setIssue("");
    try {
      await select(change.source_id, change.current_revision, abort.signal);
    } catch (error) {
      if (!abort.signal.aborted) setIssue(error instanceof Error ? error.message : "无法选择当前项目表格。");
    } finally {
      if (!abort.signal.aborted) setPending(false);
    }
  }

  async function checkLocal() {
    if (!project || pending) return;
    request.current?.abort();
    const abort = new AbortController();
    request.current = abort;
    setPending(true);
    setLocal(undefined);
    setLocalIssue(false);
    try {
      const result = await client.write<{ items: { source_id: string; state: LocalState }[] }>(
        "/projects/" + pathId(project) + "/local-folder/report-inputs", "POST",
        { conversation_id: conversation, reply_id: reply }, undefined, abort.signal,
      );
      if (!abort.signal.aborted) setLocal(Object.fromEntries(result.items.map(item => [item.source_id, item.state])));
    } catch {
      if (!abort.signal.aborted) setLocalIssue(true);
    } finally {
      if (!abort.signal.aborted) setPending(false);
    }
  }

  const localLabels: Record<LocalState, string> = {
    same: "与此次发布对应的原件版本相同", changed: "本机原件已变化", unavailable: "本机原件当前不可读取",
    unchecked: "未检查本机原件",
  };

  return <section className="dara-recovery-section" aria-label="项目报告输入变化">
    <h4>项目报告输入变化</h4>
    <p>服务器只比较已发布的项目表格版本。本机原件需在对应授权设备核对。</p>
    {issue && <p role="alert">{issue}</p>}
    {review?.status === "current" && <p>已核验报告所用的项目表格版本仍一致。</p>}
    {review?.status === "unavailable" && <p>当前权限或来源状态不足以复核全部输入。</p>}
    {review?.watch_paused && <p>当前账号或范围的主动提示已暂停。</p>}
    {review?.paused && <p>此报告的提示已暂停。</p>}
    {review && review.changes.length > 0 && <>
      <p role="status">{review.status === "seen" ? "本次输入变化已查看。" : "项目输入已更新。原报告仍对应运行时所用版本。"}</p>
      <ul>{review.changes.map(change => <li key={change.source_id}>
        {change.name} · 原版本 {change.used_revision} · 当前版本 {change.current_revision}
        {select && <button type="button" className="dara-chip" disabled={pending}
          onClick={() => void choose(change)}>在原会话选此版本</button>}
      </li>)}</ul>
      <p>重新核算时请在原会话核对并确认全部当前输入。</p>
    </>}
    {project && review && review.sources.length > 0 && <>
      {local ? <ul>{review.sources.map(source => <li key={source.source_id}>
        {source.name}{review.sources.filter(item => item.name === source.name).length > 1 ? " · " + source.source_id.slice(-8) : ""}
        {" · " + localLabels[local[source.source_id] ?? "unchecked"]}
      </li>)}</ul> : <p>{localIssue ? "此设备未能核对本机原件。" : "未检查本机原件。"}</p>}
      <button type="button" className="dara-chip" disabled={pending} onClick={() => void checkLocal()}>检查本机原件</button>
    </>}
    <div className="dara-harness-row">
      <button type="button" className="dara-chip" disabled={pending} onClick={() => void refresh()}>复核最新版本</button>
      {review && <button type="button" className="dara-chip" disabled={pending}
        onClick={() => void refresh({ paused: !review.paused })}>{review.paused ? "恢复此报告的提示" : "暂停此报告的提示"}</button>}
      {review?.status === "changed" && review.fingerprint && <button type="button" className="dara-chip" disabled={pending}
        onClick={() => { if (review.fingerprint) void refresh({ seen_fingerprint: review.fingerprint }); }}>标记这次变化已查看</button>}
    </div>
  </section>;
}
