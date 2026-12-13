import { useEffect, useState } from "react";
import { FileSpreadsheet, Image } from "lucide-react";
import { Dialog } from "./components";
import { PreviewTable } from "./HarnessArtifacts";
import { convPath, key, pathId, type HarnessClient, type MessageInput } from "./harnessClient";
import { loadTablePreview, TablePreviewError, tablePreviewMessage } from "./harnessTable";

type Lineage = { nodes: { id: string; kind: string; name: string; revision?: number; upstream?: string[] }[] };

function InputDetail({ client, path, input, close }: {
  client: HarnessClient; path: string; input: MessageInput; close: () => void;
}) {
  const [tab, setTab] = useState<"sample" | "lineage">("sample");
  const [attempt, setAttempt] = useState<{ requestKey?: string }>({});
  const [result, setResult] = useState<{ sample?: unknown; lineage?: Lineage; error?: string; taskEnded?: boolean }>();
  useEffect(() => {
    let active = true;
    const request = tab === "sample" ? loadTablePreview(client, path, attempt).then(sample => ({ sample }))
      : client.get<Lineage>(path + "/lineage").then(lineage => ({ lineage }));
    void request.then(value => { if (active) setResult(value); })
      .catch(problem => {
        if (!active) return;
        const taskEnded = problem instanceof TablePreviewError && problem.taskEnded;
        // A no-key open can rediscover a failure left before a service restart.
        if (tab === "sample" && !attempt.requestKey && problem instanceof TablePreviewError &&
            problem.reason === "service" && taskEnded) {
          setAttempt({ requestKey: "history-preview-recovery-v1" });
          return;
        }
        setResult({ error: tablePreviewMessage(problem), taskEnded });
      });
    return () => { active = false; };
  }, [client, path, tab, attempt]);
  return <Dialog title={input.name} close={close} className="dara-data-preview">
    <small>本次使用的版本 {input.revision}</small>
    <div className="dara-harness-selected-files">{(["sample", "lineage"] as const).map(value =>
      <button className="dara-chip" key={value} type="button" aria-pressed={tab === value}
        onClick={() => { if (tab !== value) { setResult(undefined); setTab(value); } }}>{value === "sample" ? "数据预览" : "查看来源"}</button>)}</div>
    {!result ? <p role="status">正在读取…</p> : result.error ? <p role="alert">{result.error}
      <button className="dara-chip" type="button" onClick={() => {
        setResult(undefined);
        setAttempt({ requestKey: tab === "sample" && (result.taskEnded || !attempt.requestKey) ? key() : attempt.requestKey });
      }}>重试</button></p>
      : result.lineage ? <ul>{result.lineage.nodes.map(node => <li key={node.id}>
        {node.kind === "source" && result.lineage?.nodes.length === 1 ? input.name : node.name}
        {node.revision !== undefined && ` · 版本 ${node.revision}`}{!!node.upstream?.length && ` ← ${node.upstream.join("、")}`}
      </li>)}</ul> : <PreviewTable value={result.sample} label={input.name} />}
  </Dialog>;
}

export function HarnessMessageInputs({ client, cid, mid, inputs, showVersions = false }: {
  client: HarnessClient; cid: string; mid: string; inputs: MessageInput[]; showVersions?: boolean;
}) {
  const [opened, setOpened] = useState<string>();
  const item = inputs.find(input => input.id === opened);
  return <div className="dara-harness-selected-files">{inputs.map(input => input.media === "table"
    ? <button key={input.id} type="button" className="dara-chip" onClick={() => setOpened(input.id)}>
      <FileSpreadsheet size={15} />{input.name}{showVersions && input.revision !== undefined && " · 版本 " + input.revision}</button>
    : <span key={input.id} className="dara-harness-selected-file"><Image size={15} />{input.name}</span>)}
    {item && <InputDetail key={cid + "/" + mid + "/" + item.id} client={client} input={item} path={convPath(cid) + "/messages/" + pathId(mid) + "/inputs/" + pathId(item.id)}
      close={() => setOpened(undefined)} />}
  </div>;
}
