import { useEffect, useRef, useState } from "react";
import { Bell, BellRing } from "lucide-react";
import { Link } from "react-router-dom";
import { HarnessError, type HarnessClient } from "./harnessClient";
import { transformPath, transformWatchPath, type TransformRegistration } from "./transformWatchApi";

function message(problem: unknown) {
  return problem instanceof Error ? problem.message : "请重试。";
}

export function HarnessTransformRegistration({ client, taskId }: { client: HarnessClient; taskId: string }) {
  const [view, setView] = useState<TransformRegistration>();
  const [readError, setReadError] = useState("");
  const [writeError, setWriteError] = useState("");
  const [saving, setSaving] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const scope = useRef<AbortController | null>(null);
  const writing = useRef(false);
  const base = transformPath(taskId);

  useEffect(() => {
    const request = new AbortController();
    scope.current = request;
    writing.current = false;
    setView(undefined);
    setSaving(false);
    setReadError("");
    setWriteError("");
    void client.get<TransformRegistration>(base + "/registration", request.signal).then(result => {
      if (!request.signal.aborted) setView(result);
    }).catch(problem => {
      if (!request.signal.aborted && !(problem instanceof HarnessError && [403, 404].includes(problem.status))) {
        setReadError(message(problem));
      }
    });
    return () => request.abort();
  }, [client, base, attempt]);

  async function follow() {
    const request = scope.current;
    if (!request || request.signal.aborted || writing.current) return;
    writing.current = true;
    setSaving(true);
    setWriteError("");
    try {
      await client.write(base + "/register", "POST");
      if (request.signal.aborted) return;
      setView({ state: "active", can_register: false });
      try {
        const result = await client.get<TransformRegistration>(base + "/registration", request.signal);
        if (!request.signal.aborted) setView(result);
      } catch (problem) {
        if (!request.signal.aborted) setReadError(message(problem));
      }
    } catch (problem) {
      if (!request.signal.aborted) setWriteError(message(problem));
    } finally {
      if (!request.signal.aborted) {
        writing.current = false;
        setSaving(false);
      }
    }
  }

  if (readError && !view) return <div className="dara-transform-follow">
    <button type="button" onClick={() => setAttempt(value => value + 1)}>重试读取关注状态</button>
    <p role="alert">{readError}</p>
  </div>;
  if (view?.state === "active" || view?.state === "stopped") return <div className="dara-transform-follow">
    <Link className="dara-transform-follow-link" to={transformWatchPath(taskId)} title="在关注页管理">
      <BellRing size={15} aria-hidden="true" />已关注
    </Link>
    {view.state === "stopped" && <small>已暂停</small>}
    {readError && <p role="status">已登记，暂时无法读取最新状态。</p>}
  </div>;
  if (!view?.can_register) return null;
  return <div className="dara-transform-follow">
    <button type="button" disabled={saving} title="源表有新版本时按原步骤重新整理" onClick={() => void follow()}>
      <Bell size={15} aria-hidden="true" />{saving ? "正在关注…" : "关注"}
    </button>
    {writeError && <p role="alert">关注未能登记。{writeError}</p>}
  </div>;
}
