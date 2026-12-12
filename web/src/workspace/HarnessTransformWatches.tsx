import { useEffect, useRef, useState } from "react";
import { Table2 } from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";
import { HarnessError, pathId, type HarnessClient } from "./harnessClient";
import { transformPath, type TransformRegistration, type TransformWatch } from "./transformWatchApi";

const progressLabels: Record<string, string> = {
  current: "等待源表更新",
  upstream_transform_pending: "等待重新整理完成",
  upstream_transform_failed: "最近一次重新整理失败",
  forbidden: "源表访问权限已变化",
};

function errorMessage(error: unknown) { return error instanceof Error ? error.message : "操作未完成，请重试。"; }

export function HarnessTransformWatches({ client }: { client: HarnessClient }) {
  const [search] = useSearchParams();
  const task = search.get("transform");
  const [items, setItems] = useState<TransformWatch[]>();
  const [loadError, setLoadError] = useState("");
  const [writeError, setWriteError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [saving, setSaving] = useState<string>();
  const writing = useRef(false);
  const target = useRef<HTMLElement>(null);
  const hasTarget = !!task && !!items?.some(item => item.task_id === task);

  useEffect(() => {
    const controller = new AbortController();
    setLoadError("");
    void client.get<{ items: TransformWatch[] }>("/me/transform-watches", controller.signal).then(result => {
      if (!controller.signal.aborted) setItems(result.items);
    }).catch(error => {
      if (!controller.signal.aborted) setLoadError(errorMessage(error));
    });
    return () => controller.abort();
  }, [client, attempt]);

  useEffect(() => {
    if (!hasTarget || !target.current) return;
    target.current.focus({ preventScroll: true });
    target.current.scrollIntoView({ block: "nearest" });
  }, [hasTarget, task]);

  async function change(watch: TransformWatch) {
    if (writing.current) return;
    writing.current = true;
    setSaving(watch.id);
    setWriteError("");
    try {
      const result = await client.write<TransformRegistration>(transformPath(watch.task_id) + "/registration", "PATCH", { paused: !watch.paused });
      if (result.state !== "active" && result.state !== "stopped") {
        setItems(old => old?.filter(item => item.id !== watch.id));
        setWriteError("该结果已无法管理，请从原对话查看最新状态。");
      } else {
        setItems(old => old?.map(item => item.id === watch.id ? {
          ...item, paused: result.state === "stopped", output_revision: result.output_revision, progress: result.progress,
        } : item));
      }
    } catch (error) {
      if (error instanceof HarnessError && [403, 404].includes(error.status)) {
        setItems(old => old?.filter(item => item.id !== watch.id));
      }
      setWriteError(errorMessage(error));
    } finally {
      writing.current = false;
      setSaving(undefined);
    }
  }

  return <section className="dara-transform-watches" aria-label="源表关注">
    <header className="dara-attention-heading"><div><h2>源表关注</h2>
      <p>源表有新版本时，按原步骤重新整理。恢复关注时会检查暂停期间的源表更新。</p></div></header>
    {loadError && <p role="alert">{loadError} <button type="button" className="dara-secondary" onClick={() => setAttempt(value => value + 1)}>重新加载</button></p>}
    {!items && !loadError && <p role="status">正在读取源表关注…</p>}
    {!task && items?.length === 0 && <p className="dara-attention-empty">从聊天里的整理结果可以关注源表。</p>}
    {task && items && !hasTarget && <p className="dara-attention-empty">当前账号没有可管理的这项关注。</p>}
    {items?.map(watch => {
      const selected = watch.task_id === task;
      return <article key={watch.id} className="dara-web-rule dara-transform-watch"
        ref={selected ? target : undefined} tabIndex={selected ? -1 : undefined} data-selected={selected || undefined} aria-label={watch.title}>
        <div className="dara-web-rule-head"><Table2 size={18} aria-hidden="true" /><div>
          <h3>{watch.title}</h3>
          {!!watch.source_names.length && <p className="dara-transform-watch-source">源表 {watch.source_names.join("、")}</p>}
        </div><span>{watch.paused ? "已暂停" : "已启用"}</span></div>
        <div className="dara-web-check">
          {watch.project_name && <span>{watch.project_name}</span>}
          {watch.output_revision !== undefined && <span>最近整理结果 版本 {watch.output_revision}</span>}
          {!watch.paused && <span>{(watch.progress && progressLabels[watch.progress]) || progressLabels.current}</span>}
        </div>
        <div className="dara-web-controls">
          <button type="button" className="dara-secondary" disabled={!!saving} onClick={() => void change(watch)}>
            {saving === watch.id ? "正在保存…" : watch.paused ? "恢复" : "暂停"}
          </button>
          {watch.conversation_id && <Link className="dara-secondary" to={"/chat/" + pathId(watch.conversation_id)}>查看原对话</Link>}
        </div>
      </article>;
    })}
    {writeError && <p role="alert">{writeError}</p>}
  </section>;
}
