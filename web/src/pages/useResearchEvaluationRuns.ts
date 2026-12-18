import { useEffect, useRef, useState } from "react";
import { pathId, type HarnessClient } from "../workspace/harnessClient";

export type EvaluationRun = {
  id: string;
  status: "queued" | "running" | "completed" | "failed" | "timed_out" | "cancelled";
  cancel_requested: boolean;
  created_at: string;
  updated_at: string;
  problem: string | null;
  result: unknown;
};

export const evaluationActive = (run: EvaluationRun) => run.status === "queued" || run.status === "running";
export const evaluationError = (error: unknown, fallback: string) => error instanceof Error ? error.message : fallback;
export const evaluationRunPath = (runsPath: string, id: string) => runsPath + "/" + pathId(id);

function newerRun<Run extends EvaluationRun>(current: Run | undefined, next: Run): Run {
  if (!current) return next;
  if (Date.parse(current.updated_at) > Date.parse(next.updated_at)) return current;
  if (evaluationActive(next) && (!evaluationActive(current) || (current.status === "running" && next.status === "queued") ||
      (current.cancel_requested && !next.cancel_requested))) return current;
  if (current.status === next.status && current.result && !next.result) return { ...next, result: current.result };
  return next;
}

function updateRun<Run extends EvaluationRun>(current: Run[] | undefined, next: Run) {
  const items = current ?? [];
  if (!items.some(run => run.id === next.id)) return [next, ...items];
  return items.map(run => run.id === next.id ? newerRun(run, next) : run);
}

export function useResearchEvaluationRuns<Run extends EvaluationRun>(client: HarnessClient | undefined, runsPath: string,
                                                                     fallback: string) {
  const [runs, setRuns] = useState<Run[]>();
  const [selectedId, setSelectedId] = useState<string>();
  const [reload, setReload] = useState(0);
  const [detailReload, setDetailReload] = useState(0);
  const [historyError, setHistoryError] = useState("");
  const [detailError, setDetailError] = useState<{ id: string; message: string }>();
  const [loaded, setLoaded] = useState<{ id: string; status: EvaluationRun["status"] }>();
  const writeVersion = useRef(0);
  const hasActive = Boolean(runs?.some(evaluationActive));
  const selected = runs?.find(run => run.id === selectedId) ?? runs?.[0];
  const currentId = selected?.id;
  const currentStatus = selected?.status;

  useEffect(() => {
    if (!client) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function refresh(service: HarnessClient) {
      const before = writeVersion.current;
      try {
        const { items } = await service.get<{ items: Run[] }>(runsPath, signal);
        if (signal.aborted) return;
        if (before === writeVersion.current) {
          setRuns(current => items.map(run => newerRun(current?.find(old => old.id === run.id), run)));
        }
        setHistoryError("");
      } catch (error) {
        if (!signal.aborted) setHistoryError(evaluationError(error, fallback));
      }
      if (hasActive && !signal.aborted) timer = setTimeout(() => void refresh(service), 1200);
    }
    void refresh(client);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [client, hasActive, reload, runsPath, fallback]);

  useEffect(() => {
    if (!client || !currentId) return;
    const controller = new AbortController();
    const { signal } = controller;
    void client.get<Run>(evaluationRunPath(runsPath, currentId), signal).then(run => {
      if (!signal.aborted) {
        setRuns(current => updateRun(current, run));
        setLoaded({ id: run.id, status: run.status });
        setDetailError(undefined);
      }
    }).catch(error => {
      if (!signal.aborted) setDetailError({ id: currentId, message: evaluationError(error, fallback) });
    });
    return () => controller.abort();
  }, [client, currentId, currentStatus, detailReload, reload, runsPath, fallback]);

  function record(run: Run, select = false) {
    writeVersion.current++;
    setRuns(current => updateRun(current, run));
    if (select) setSelectedId(run.id);
  }

  function open(id: string) {
    setSelectedId(id);
    setDetailReload(attempt => attempt + 1);
  }

  const refresh = () => setReload(attempt => attempt + 1);
  const detailsLoaded = loaded?.id === currentId && loaded?.status === currentStatus;
  return { runs, selected, reload, historyError, detailError, detailsLoaded, record, open, refresh };
}
