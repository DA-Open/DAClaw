import { useEffect, useRef, useState, type FormEvent } from "react";
import { Dialog } from "./components";
import { HarnessError, pathId, type HarnessClient } from "./harnessClient";
import { localFolderPreview, localFolderStatus, type LocalFolderPreview } from "./harnessLocalFolderTreeApi";

type Omission = { code: string; count: number; paths: string[] };
type Candidate = {
  path: string;
  format: string;
  size_bytes: number;
  modified_at: string;
  months: string[];
  archived: boolean;
  headers: string[];
  column_count: number | null;
  matching_lines: number[];
  reasons?: string[];
  omissions?: Omission[];
};
type Discovery = {
  candidates: Candidate[];
  requested_months: string[];
  missing_months: string[];
  coverage: { examined_entries: number; sampled_files: number; other_months: number; omissions: Omission[] };
};

const reasons: Record<string, string> = {
  name: "路径匹配", month: "月份匹配", header: "表头匹配", text: "文本匹配",
};
const omissions: Record<string, string> = {
  excluded: "用户排除", hidden_or_protected: "隐藏或受保护", unsafe_entry: "链接或不受支持的对象",
  depth_limit: "超出目录深度", entry_limit: "目录条目达到上限", unreadable: "无法稳定读取",
  unsupported_format: "格式未纳入查找", time_limit: "扫描时间达到上限", byte_limit: "样本字节达到上限",
  sample_limit: "样本文件达到上限", metadata_only: "只检查文件名和元信息", protected_content: "受保护内容",
  header_unavailable: "无法在样本内读取完整表头", text_prefix_only: "正文只查了开头", result_limit: "匹配项超出显示上限",
};
const formatMonth = (value: string) => value.includes("-") ? value : Number(value) + "月（年份未知）";
const textFile = (candidate: Candidate) => candidate.format === "txt" || candidate.format === "md";

function Omissions({ items }: { items: Omission[] }) {
  if (!items.length) return null;
  return <details>
    <summary>查看未查范围与限制</summary>
    <ul>{items.map(item => <li key={item.code}>
      {omissions[item.code] || item.code} · {item.count}
      {!!item.paths.length && <span>（例如 {item.paths.join("、")}）</span>}
    </li>)}</ul>
  </details>;
}

function CandidateDetails({ item }: { item: Candidate }) {
  return <>
    <p>{item.months.length ? item.months.map(formatMonth).join("、") : "月份未知"}
      {item.archived && " · 归档或备份"}
      {" · " + item.format.toUpperCase() + " · " + item.size_bytes.toLocaleString() + " 字节"}
      {" · 修改 " + new Date(item.modified_at).toLocaleDateString()}
    </p>
    {!!item.reasons?.length && <p>{item.reasons.map(reason => reasons[reason]).join("、")}</p>}
    {!!item.headers.length && <p>表头 {item.headers.join("、")}{(item.column_count ?? 0) > item.headers.length && "、…"}</p>}
    {!!item.matching_lines.length && <p>命中行 {item.matching_lines.join("、")}</p>}
    <Omissions items={item.omissions ?? []} />
  </>;
}

export type DiscoveryHandoff = { kind: "evidence"; paths: string[] } | { kind: "csv" | "policy"; path: string };

function DiscoveryPanel({client, projectId, checking, onEvidence, onReconciliation}: {
  client: HarnessClient; projectId: string; checking: boolean;
  onEvidence?: (paths: string[]) => void;
  onReconciliation?: (file: { kind: "csv" | "policy"; path: string }) => void;
}) {
  const [question, setQuestion] = useState("");
  const [months, setMonths] = useState("");
  const [exclude, setExclude] = useState("");
  const [exactPath, setExactPath] = useState("");
  const [results, setResults] = useState<Discovery>();
  const [details, setDetails] = useState<Candidate>();
  const [preview, setPreview] = useState<LocalFolderPreview>();
  const [picked, setPicked] = useState<string[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const live = useRef<AbortController>(undefined);
  const endpoint = "/projects/" + pathId(projectId) + "/local-folder/discovery";

  useEffect(() => {
    function clearOnFocus() {
      live.current?.abort();
      setResults(undefined);
      setDetails(undefined);
      setPreview(undefined);
      setBusy(false);
    }
    window.addEventListener("focus", clearOnFocus);
    return () => {
      window.removeEventListener("focus", clearOnFocus);
      live.current?.abort();
    };
  }, [client, projectId]);

  function begin() {
    live.current?.abort();
    const request = new AbortController();
    live.current = request;
    setError("");
    setBusy(true);
    return request;
  }

  async function search(event: FormEvent) {
    event.preventDefault();
    if (checking) return;
    const request = begin();
    setResults(undefined);
    setDetails(undefined);
    setPreview(undefined);
    setPicked([]);
    try {
      const result = await client.write<Discovery>(endpoint, "POST", {
        question: question.trim(),
        months: months.split(/[\s,，]+/u).filter(Boolean),
        exclude: exclude.split("\n").map(text => text.trim()).filter(Boolean),
      }, undefined, request.signal);
      if (!request.signal.aborted) setResults(result);
    } catch (problem) {
      if (!request.signal.aborted) setError(String(problem));
    } finally {
      if (!request.signal.aborted) setBusy(false);
    }
  }

  async function inspect(path: string) {
    if (checking) return;
    const request = begin();
    setDetails(undefined);
    setPreview(undefined);
    try {
      const result = await client.get<Candidate>(endpoint + "/inspect?" + new URLSearchParams({ path }), request.signal);
      if (!request.signal.aborted) {
        if (result.path !== path) throw new Error("文件已变化，请重新指定相对路径。");
        setDetails(result);
        setPicked(items => items.includes(path) ? items : [...items, path]);
      }
    } catch (problem) {
      if (!request.signal.aborted) {
        setResults(undefined);
        setPicked([]);
        setError(String(problem));
      }
    } finally {
      if (!request.signal.aborted) setBusy(false);
    }
  }

  async function openText(path: string) {
    if (checking) return;
    const request = begin();
    setPreview(undefined);
    try {
      const body = await localFolderPreview(client, projectId, path, request.signal);
      if (!request.signal.aborted && body.path === path) setPreview(body);
    } catch (problem) {
      if (!request.signal.aborted) {
        setResults(undefined);
        setDetails(undefined);
        setPicked([]);
        setError(String(problem));
      }
    } finally {
      if (!request.signal.aborted) setBusy(false);
    }
  }

  function excludeParent(path: string) {
    const parent = path.split("/").slice(0, -1).join("/");
    if (parent) setExclude(value => new Set(value.split("\n").map(text => text.trim())).has(parent)
      ? value : [value.trim(), parent].filter(Boolean).join("\n"));
  }

  const pickedText = picked.filter(path => /\.(txt|md)$/i.test(path));
  return <div className="dara-harness-settings-body">
    <p>仅在本机查找。选中的资料留在本机，供你核对。</p>
    <form className="dara-dialog-form" onSubmit={event => void search(event)}>
      <label>要找什么<input value={question} maxLength={1000} onChange={event => setQuestion(event.target.value)}
        placeholder="例如比较一月与二月的订单和退款" /></label>
      <label>限定月份（可选）<input value={months} maxLength={100} onChange={event => setMonths(event.target.value)}
        placeholder="例如 2026-01, 2026-02" /></label>
      <label>排除相对目录（每行一个）<textarea value={exclude} maxLength={1024}
        onChange={event => setExclude(event.target.value)} placeholder="例如 归档/旧报表" /></label>
      <button className="dara-primary" disabled={busy || checking || question.trim().length < 2}>
        {results ? "按当前条件重新查找" : "开始查找"}
      </button>
    </form>
    <form className="dara-dialog-form" onSubmit={event => { event.preventDefault(); void inspect(exactPath.trim()); }}>
      <label>直接核对一个相对文件<input value={exactPath} maxLength={512} onChange={event => setExactPath(event.target.value)}
        placeholder="例如 2026-02/退款.csv" /></label>
      <button className="dara-secondary" disabled={busy || checking || !exactPath.trim()}>核对指定文件</button>
    </form>
    {busy && <p role="status">正在读取本机资料…</p>}
    {error && <p role="alert">{error}</p>}
    {!!picked.length && <section aria-label="本机已选择的资料">
      <p role="status">{checking ? "正在核对目录授权，已选资料暂不可用。" : "已选 " + picked.length + " 项"}</p>
      {!!pickedText.length && onEvidence && <button type="button" className="dara-secondary"
        disabled={checking || busy || pickedText.length > 4} onClick={() => onEvidence(pickedText)}>将选中文本带入提问</button>}
      {onEvidence && pickedText.length > 4 && <p>每次提问最多选择四份文本。</p>}
      {!checking && <ul>{picked.map(path => <li key={path}>{path} <button type="button" className="dara-chip" onClick={() => {
        setPicked(items => items.filter(value => value !== path));
        if (details?.path === path) {
          setDetails(undefined);
          setPreview(undefined);
        }
      }}>移除</button>
        {onReconciliation && /\.csv$/i.test(path) && <button type="button" className="dara-chip" disabled={busy || checking}
          onClick={() => onReconciliation({ kind: "csv", path })}>带入订单退款核算</button>}
        {onReconciliation && /\.(txt|md)$/i.test(path) && <button type="button" className="dara-chip" disabled={busy || checking}
          onClick={() => onReconciliation({ kind: "policy", path })}>作为核算口径</button>}
      </li>)}</ul>}
    </section>}
    {details && <section aria-label="选中文件">
      <h4>{details.path}</h4>
      <CandidateDetails item={details} />
      {textFile(details) && <button type="button" className="dara-secondary" disabled={busy || checking || details.size_bytes > 64 * 1024}
        onClick={() => void openText(details.path)}>{details.size_bytes > 64 * 1024 ? "正文超过 64 KiB" : "预览正文"}</button>}
      {preview && <pre>{preview.text}</pre>}
    </section>}
    {results && <section aria-label="本机查找结果">
      <p>查看 {results.coverage.examined_entries} 个目录条目，抽查 {results.coverage.sampled_files} 份文件。</p>
      {!!results.coverage.other_months && <p>已略过 {results.coverage.other_months} 个其他月份的文件。</p>}
      {!!results.missing_months.length && <p role="status">在已查范围内未找到 {results.missing_months.map(formatMonth).join("、")}。</p>}
      <Omissions items={results.coverage.omissions} />
      {results.candidates.length === 0 && <p>已查范围内没有匹配资料。可以修改条件或直接核对文件。</p>}
      <ul>{results.candidates.map(candidate => <li key={candidate.path}>
        <h4>{candidate.path}</h4>
        <CandidateDetails item={candidate} />
        <button type="button" className="dara-chip" disabled={busy || checking} onClick={() => void inspect(candidate.path)}>
          {picked.includes(candidate.path) ? "重新核对" : "选择并核对"}
        </button>
        {candidate.path.includes("/") && <button type="button" className="dara-chip" disabled={busy}
          onClick={() => excludeParent(candidate.path)}>排除此文件所在目录</button>}
      </li>)}</ul>
    </section>}
  </div>;
}

type DiscoveryProps = {
  client: HarnessClient;
  projectId: string;
  inline?: boolean;
  onHandoff?: (value: DiscoveryHandoff) => void;
  evidence?: boolean;
  reconciliation?: boolean;
};

export function HarnessLocalFolderDiscovery({ connected, ...props }: DiscoveryProps & { connected: boolean }) {
  return connected ? <ConnectedDiscovery key={props.projectId} {...props} /> : null;
}

function ConnectedDiscovery({ client, projectId, inline = false, onHandoff, evidence, reconciliation }: DiscoveryProps) {
  const [openFor, setOpenFor] = useState<HarnessClient>();
  const [availableFor, setAvailableFor] = useState<HarnessClient>();
  const [checking, setChecking] = useState(false);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let check: AbortController | undefined;
    function refresh() {
      check?.abort();
      const next = new AbortController();
      check = next;
      setChecking(true);
      setFailed(false);
      void localFolderStatus(client, projectId, next.signal).then(status => {
        if (next.signal.aborted) return;
        setAvailableFor(status.status === "available" ? client : undefined);
        if (status.status !== "available") setOpenFor(undefined);
      }).catch(problem => {
        if (next.signal.aborted) return;
        if (problem instanceof HarnessError && [401, 403, 404].includes(problem.status)) {
          setAvailableFor(undefined);
          setOpenFor(undefined);
        } else {
          setFailed(true);
        }
      }).finally(() => { if (!next.signal.aborted) setChecking(false); });
    }
    refresh();
    window.addEventListener("focus", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      check?.abort();
    };
  }, [client, projectId, retry]);
  if (availableFor !== client) return null;
  const open = openFor === client;
  function handoff(value: DiscoveryHandoff) {
    if (checking || failed) return;
    setOpenFor(undefined);
    onHandoff?.(value);
  }
  const panel = open ? <>{failed && <div role="alert">暂未收到目录核验结果。
    <button type="button" className="dara-secondary" onClick={() => setRetry(value => value + 1)}>重查目录授权</button></div>}
    <DiscoveryPanel key={projectId} client={client} projectId={projectId} checking={checking || failed}
    onEvidence={evidence && onHandoff ? paths => handoff({ kind: "evidence", paths }) : undefined}
    onReconciliation={reconciliation && onHandoff ? handoff : undefined} /></> : null;
  return <section aria-label="本机资料发现">
    <button type="button" className="dara-secondary" aria-expanded={open}
      onClick={() => setOpenFor(open ? undefined : client)}>
      查找本机资料
    </button>
    {inline ? panel : open && <Dialog title="查找本机资料" close={() => setOpenFor(undefined)} className="dara-harness-settings">
      {panel}
    </Dialog>}
  </section>;
}
