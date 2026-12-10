import { useEffect, useMemo, useRef, useState } from "react";
import {
  Wand2, Database, Loader2, Download, FileJson, FileSpreadsheet, FileText,
  Table2, Sparkles, History, X, ChevronRight, CheckCircle2, Circle, Hash, Type, Calendar, Braces, ToggleLeft, Clock, Layers,
} from "lucide-react";
import { finalizeResearch, researchBase, researchPath, restoreLegacyResearchResult, runHarnessSynthesis, savedResearchResult,
  type ResearchProgress, type ResearchResult, type ResearchSource, type SavedResearch } from "../workspace/harnessResearch";
import { pathId, type HarnessClient, type Page, type Project, type Source } from "../workspace/harnessClient";
import { Dialog } from "../workspace/components";
import { api } from "@/lib/api";
import type { DATableInfo } from "@/lib/api";
import { useI18n } from "@/i18n";
import { Link } from "react-router-dom";

// Data Synthesis workbench (Research → Data Synthesis).
// Two pipelines:
//   • training  — turn a connected DB / SQL into LLM training data (text2sql / qa / instruction)
//   • table     — fabricate an arbitrary research-style table from a prompt
// Connected runs use the account archive. The demo keeps its existing local history.

type Mode = "training" | "table";
type Style = "text2sql" | "qa" | "instruction" | "s3eval";
type Fmt = "jsonl" | "csv" | "xlsx" | "parquet";

const HISTORY_KEY = "daclaw.synth.history.v1";
const MAX_HISTORY = 15;
const archiveLabels = {
  pending: ["生成中", "In progress"], ready: ["已归档", "Archived"], failed: ["运行失败", "Failed"],
  unavailable: ["原始来源不可访问", "Original source unavailable"],
};
const progressLabels: Record<ResearchProgress, [string, string]> = {
  sql: ["正在执行合成 SQL", "Executing the synthetic SQL"],
  submitting: ["正在提交合成任务", "Submitting synthesis task"],
  queued: ["合成任务已进入队列", "Synthesis task queued"],
  running: ["模型任务正在运行", "Model task running"],
  reading: ["正在读取并校验结果", "Reading and checking the result"],
};

type SynthRun = { id: string; at: number; label: string; mode: Mode; result: ResearchResult };

function loadHistory(key: string): SynthRun[] {
  try {
    const stored = JSON.parse(localStorage.getItem(key) || "[]");
    return Array.isArray(stored) ? stored : [];
  } catch { return []; }
}
function persistHistory(key: string, h: SynthRun[]) {
  try { localStorage.setItem(key, JSON.stringify(h.slice(0, MAX_HISTORY))); } catch { /* quota */ }
}

function originPath(origin: NonNullable<ResearchResult["origin"]>) {
  return "/chat/" + pathId(origin.conversation_id) + "?message=" + pathId(origin.message_id);
}

const STYLE_LABEL: Record<Style, { en: string; zh: string; desc_en: string; desc_zh: string }> = {
  text2sql: { en: "Text-to-SQL", zh: "Text-to-SQL", desc_en: "NL question → SQL pairs", desc_zh: "自然语言问题 → SQL 配对" },
  qa: { en: "Q&A", zh: "问答", desc_en: "grounded question/answer", desc_zh: "基于数据的问答" },
  instruction: { en: "Instruction", zh: "指令微调", desc_en: "instruction/input/output triples", desc_zh: "指令/输入/输出三元组" },
  s3eval: { en: "SQL-Exec eval", zh: "SQL 执行评测", desc_en: "synthetic SQL with execution-checked answers", desc_zh: "合成 SQL 并执行取得答案" },
};

function fmtIcon(f: string) {
  if (f === "jsonl") return <FileJson className="h-3.5 w-3.5 text-amber-300" />;
  if (f === "xlsx") return <FileSpreadsheet className="h-3.5 w-3.5 text-emerald-400" />;
  if (f === "csv") return <FileText className="h-3.5 w-3.5 text-cyan-300" />;
  return <Database className="h-3.5 w-3.5 text-violet-300" />;
}

const TABLE_EXAMPLES = [
  "A clinical trial patient cohort: demographics, treatment arm, baseline vitals, outcomes.",
  "E-commerce transactions with customer, product, price, discount, channel, and timestamp.",
  "IoT sensor readings: device id, location, temperature, humidity, battery, reading time.",
  "Academic papers: title, authors, venue, year, citations, field, abstract snippet.",
];

export default function SynthesisPage({ account, client }: { account: string; client?: HarnessClient }) {
  const { locale } = useI18n();
  const zh = locale === "zh";
  const historyKey = client ? "daraos.research.history:" + account : account === "primary" ? HISTORY_KEY : `${HISTORY_KEY}:${account}`;
  const [mode, setMode] = useState<Mode>("training");
  const [style, setStyle] = useState<Style>("text2sql");
  const [tables, setTables] = useState<DATableInfo[]>([]);
  const [sourcesUnavailable, setSourcesUnavailable] = useState(false);
  const [selTable, setSelTable] = useState<string>("");
  const [sql, setSql] = useState("");
  const [spec, setSpec] = useState("");
  const [extra, setExtra] = useState("");
  const [count, setCount] = useState(20);
  const [formats, setFormats] = useState<Fmt[]>(["jsonl"]);
  const [busy, setBusy] = useState(false);
  const [stageIdx, setStageIdx] = useState(0);
  const [remoteStage, setRemoteStage] = useState<ResearchProgress>("submitting");
  const [result, setResult] = useState<ResearchResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [history, setHistory] = useState<SynthRun[]>(() => loadHistory(historyKey));
  const [historyOpen, setHistoryOpen] = useState(false);
  const [archive, setArchive] = useState<SavedResearch[]>();
  const [archiveError, setArchiveError] = useState("");
  const [archiveRevision, setArchiveRevision] = useState(0);
  const [removing, setRemoving] = useState<SavedResearch>();
  const [removeBusy, setRemoveBusy] = useState(false);
  const [removeError, setRemoveError] = useState("");
  const seq = useRef(0);
  const [researchSources, setResearchSources] = useState<ResearchSource[]>([]);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => { ++seq.current; request.current?.abort(); }, []);
  const maxCount = client ? 100 : 2000;

  useEffect(() => {
    if (!client || !historyOpen) return;
    const abort = new AbortController();
    let timer = 0;
    async function load() {
      try {
        const result = await client!.get<{ items: SavedResearch[] }>(researchBase + "?limit=50", abort.signal);
        if (!abort.signal.aborted) { setArchive(result.items); setArchiveError(""); }
      } catch (problem) {
        if (!abort.signal.aborted) setArchiveError(problem instanceof Error ? problem.message : String(problem));
      } finally {
        if (!abort.signal.aborted) timer = window.setTimeout(() => { void load(); }, 12000);
      }
    }
    void load();
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, [client, historyOpen, archiveRevision]);

  // stages shown in the live "synthesis pipeline" while generating
  const liveStages = useMemo(() => {
    if (mode === "table") return zh ? ["设计 schema", "生成数据行", "校验与定型", "写出文件"] : ["Design schema", "Generate rows", "Validate & type", "Write files"];
    if (style === "s3eval") return zh ? ["构建合成表", "生成 SQL", "执行取答案", "写出文件"] : ["Build synthetic table", "Generate SQL", "Execute for answer", "Write files"];
    return zh ? ["读取 schema", "采样事实", "生成样本", "写出文件"] : ["Read schema", "Sample facts", "Generate examples", "Write files"];
  }, [mode, style, zh]);

  // advance the animated stage while busy
  useEffect(() => {
    if (client) return;
    if (!busy) { setStageIdx(0); return; }
    setStageIdx(0);
    const iv = setInterval(() => setStageIdx((i) => Math.min(i + 1, liveStages.length - 1)), 2200);
    return () => clearInterval(iv);
  }, [busy, client, liveStages.length]);

  useEffect(() => {
    const ctrl = new AbortController();
    async function list<T>(url: string) {
      const items: T[] = [];
      let before: string | null | undefined;
      do {
        const page: Page<T> = await client!.get<Page<T>>(url + "?limit=100" + (before ? "&before=" + pathId(before) : ""), ctrl.signal);
        items.push(...page.items); before = page.before;
      } while (before);
      return items;
    }
    async function load() {
      if (!client) { setTables((await api.daTables()).tables); return; }
      const projects = await list<Project>("/projects");
      const groups = await Promise.all(projects.map(async p => (await list<Source>("/projects/" + pathId(p.id) + "/sources"))
        .filter(s => s.available).map(s => ({ id: s.id, project: p.id, name: p.name + " / " + (s.name || s.path) }))));
      setResearchSources(groups.flat());
    }
    void load().catch(() => { if (!ctrl.signal.aborted) setSourcesUnavailable(true); });
    return () => ctrl.abort();
  }, [client]);

  const toggleFmt = (f: Fmt) =>
    setFormats((s) => (s.includes(f) ? s.filter((x) => x !== f) : [...s, f]));

  const canRun = useMemo(() => {
    if (busy || !formats.length) return false;
    if (mode === "table") return spec.trim().length > 0;
    if (style === "s3eval") return true; // self-contained, no source needed
    return (client ? !!selTable : tables.length > 0) || sql.trim().length > 0;
  }, [busy, mode, style, spec, tables.length, sql, client, selTable, formats]);

  const run = async () => {
    if (!canRun) return;
    const mine = ++seq.current;
    setBusy(true); setError(null);
    const payload: Record<string, unknown> = {
      mode, count, formats,
      extra: extra.trim() || undefined,
    };
    if (mode === "training") {
      payload.style = style;
      if (selTable) payload.tables = [selTable];
      if (sql.trim()) payload.sql = sql.trim();
    } else {
      payload.spec = spec.trim();
    }
    try {
      request.current = new AbortController();
      const source = researchSources.find(item => item.id === selTable);
      if (client && mode === "training" && style !== "s3eval" && selTable && !source) {
        throw new Error(zh ? "所选数据源已不可用，请重新选择。" : "The selected data source is unavailable. Select it again.");
      }
      const r = client ? await runHarnessSynthesis(client, { mode, style, count, formats, extra, sql, spec,
        source }, request.current.signal, state => { if (mine === seq.current) setRemoteStage(state); },
        () => { if (mine === seq.current) setArchiveRevision(v => v + 1); }) : await api.daSynthesize(payload);
      if (mine !== seq.current) return;
      if (r.ok) {
        setResult(r);
        if (client) setArchiveRevision(v => v + 1);
        else {
          const label = mode === "table" ? spec.trim().slice(0, 48) : `${style} · ${selTable || "schema"}`;
          const run: SynthRun = { id: `s_${Date.now().toString(36)}`, at: Date.now(), label, mode, result: r };
          setHistory(h => { const n = [run, ...h].slice(0, MAX_HISTORY); persistHistory(historyKey, n); return n; });
        }
      } else {
        setError(r.error || "synthesis failed");
      }
    } catch (e) {
      if (mine === seq.current) setError(String(e));
    } finally {
      if (mine === seq.current) setBusy(false);
    }
  };

  const deleteRun = (id: string) => setHistory((h) => { const n = h.filter((r) => r.id !== id); persistHistory(historyKey, n); return n; });

  async function openArchive(run: SavedResearch) {
    if (!client || busy || run.status === "unavailable") return;
    const mine = ++seq.current;
    const abort = new AbortController();
    request.current = abort;
    setBusy(true); setRemoteStage("reading"); setHistoryOpen(false); setError(null); setResult(null);
    try {
      const detail = await client.get<SavedResearch>(researchPath(run.id), abort.signal);
      const value = await finalizeResearch(client, detail, abort.signal);
      if (mine === seq.current) setResult(savedResearchResult(value));
    } catch (problem) { if (mine === seq.current) setError(problem instanceof Error ? problem.message : String(problem)); }
    finally { if (mine === seq.current) { setBusy(false); setArchiveRevision(v => v + 1); } }
  }

  async function removeArchive() {
    if (!client || !removing || removeBusy) return;
    setRemoveBusy(true); setRemoveError("");
    try {
      await client.write(researchPath(removing.id), "DELETE");
      setArchive(items => items?.filter(item => item.id !== removing.id));
      if (result?.archive_id === removing.id) setResult(null);
      setRemoving(undefined); setArchiveRevision(v => v + 1);
    } catch (problem) { setRemoveError(problem instanceof Error ? problem.message : String(problem)); }
    finally { setRemoveBusy(false); }
  }

  return (
    <div className="dara-research-synthesis relative flex h-full min-h-0 bg-background text-foreground">
      {/* config column */}
      <div className="dara-synthesis-configuration flex shrink-0 flex-col border-r border-border bg-card">
        <div className="flex items-center gap-2 border-b border-border px-4 py-3">
          <Wand2 className="h-4 w-4 text-[var(--dara-accent)]" />
          <span className="text-sm font-semibold">{zh ? "数据合成" : "Data Synthesis"}</span>
          <button
            onClick={() => setHistoryOpen((v) => !v)}
            className={`ml-auto inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-[11px] ${historyOpen ? "border-[var(--dara-accent)] bg-[var(--dara-accent)]/10 text-[var(--dara-accent)]" : "border-border text-muted-foreground hover:bg-secondary"}`}
          >
            <History className="h-3 w-3" /> {zh ? "历史" : "History"} {((archive?.length ?? 0) + history.length) > 0 && `· ${(archive?.length ?? 0) + history.length}`}
          </button>
        </div>

        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-4">
          {sourcesUnavailable && <p className="dara-research-notice" role="status">{zh ? "暂时无法读取已连接表。可以编辑配置，生成结果需要科研服务。" : "Connected tables are unavailable. You can edit the configuration and run it when the research service returns."}</p>}
          {/* pipeline picker */}
          <div>
            <div className="mb-1.5 text-[10px] font-bold uppercase tracking-wide text-muted-foreground">{zh ? "合成管线" : "Pipeline"}</div>
            <div className="grid grid-cols-2 gap-2">
              <button onClick={() => setMode("training")} className={`rounded-xl border p-3 text-left ${mode === "training" ? "border-[var(--dara-accent)] bg-[var(--dara-accent)]/10" : "border-border hover:bg-secondary"}`}>
                <Sparkles className="h-4 w-4 text-[var(--dara-accent)]" />
                <div className="mt-1 text-xs font-bold">{zh ? "LLM 训练数据" : "LLM training data"}</div>
                <div className="text-[10px] text-muted-foreground">{zh ? "从库/SQL 生成" : "from a DB / SQL"}</div>
              </button>
              <button onClick={() => setMode("table")} className={`rounded-xl border p-3 text-left ${mode === "table" ? "border-[var(--dara-accent)] bg-[var(--dara-accent)]/10" : "border-border hover:bg-secondary"}`}>
                <Table2 className="h-4 w-4 text-violet-300" />
                <div className="mt-1 text-xs font-bold">{zh ? "科研表格" : "Research table"}</div>
                <div className="text-[10px] text-muted-foreground">{zh ? "按描述生成" : "from a prompt"}</div>
              </button>
            </div>
          </div>

          {mode === "training" ? (
            <>
              {/* style */}
              <div>
                <div className="mb-1.5 text-[10px] font-bold uppercase tracking-wide text-muted-foreground">{zh ? "训练数据风格" : "Training style"}</div>
                <div className="space-y-1.5">
                  {(Object.keys(STYLE_LABEL) as Style[]).map((s) => (
                    <button key={s} onClick={() => { setStyle(s); setExtra(s === "s3eval" ? "medium" : ""); }} className={`flex w-full items-center gap-2 rounded-lg border px-2.5 py-2 text-left ${style === s ? "border-[var(--dara-accent)] bg-[var(--dara-accent)]/10" : "border-border hover:bg-secondary"}`}>
                      <div className="min-w-0 flex-1">
                        <div className="text-xs font-semibold">{zh ? STYLE_LABEL[s].zh : STYLE_LABEL[s].en}</div>
                        <div className="text-[10px] text-muted-foreground">{zh ? STYLE_LABEL[s].desc_zh : STYLE_LABEL[s].desc_en}</div>
                      </div>
                      {style === s && <ChevronRight className="h-3.5 w-3.5 text-[var(--dara-accent)]" />}
                    </button>
                  ))}
                </div>
              </div>
              {/* source (not needed for the self-contained s3eval style) */}
              {style !== "s3eval" && (
              <div>
                <div className="mb-1.5 text-[10px] font-bold uppercase tracking-wide text-muted-foreground">{zh ? "数据来源" : "Source"}</div>
                {client && researchSources.length ? (
                  <select aria-label="项目数据表" value={selTable} onChange={event => setSelTable(event.target.value)}>
                    <option value="">使用下方参考 SQL</option>
                    {researchSources.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
                  </select>
                ) : tables.length > 0 ? (
                  <select value={selTable} onChange={(e) => setSelTable(e.target.value)} className="w-full rounded-lg border border-border bg-card px-2.5 py-2 text-sm">
                    <option value="">{zh ? "全部已连接的表" : "All connected tables"}</option>
                    {tables.map((t) => <option key={t.table} value={t.table}>{t.table}{t.row_count != null ? ` (${t.row_count})` : ""}</option>)}
                  </select>
                ) : (
                  <div className="rounded-lg border border-dashed border-border px-3 py-2 text-[11px] text-muted-foreground">{zh ? "未连接数据库 — 可在下方直接粘贴 SQL" : "No DB connected — paste SQL below instead"}</div>
                )}
                <textarea value={sql} onChange={(e) => setSql(e.target.value)} rows={2} placeholder={zh ? "可选:参考 SQL(围绕它生成变体)" : "Optional: a reference SQL to build variations around"} className="mt-2 w-full resize-none rounded-lg border border-border bg-card px-2.5 py-2 font-mono text-[11px]" />
              </div>
              )}
            </>
          ) : (
            <div>
              <div className="mb-1.5 text-[10px] font-bold uppercase tracking-wide text-muted-foreground">{zh ? "表格描述" : "Table spec"}</div>
              <textarea value={spec} onChange={(e) => setSpec(e.target.value)} rows={4} placeholder={zh ? "描述你想要的表:领域、列、风格…" : "Describe the table: domain, columns, style…"} className="w-full resize-none rounded-lg border border-border bg-card px-2.5 py-2 text-sm" />
              <div className="mt-2 flex flex-wrap gap-1.5">
                {TABLE_EXAMPLES.map((ex) => (
                  <button key={ex} onClick={() => setSpec(ex)} className="rounded-full border border-border px-2 py-0.5 text-[10px] text-muted-foreground hover:bg-secondary hover:text-foreground">
                    {ex.length > 34 ? ex.slice(0, 34) + "…" : ex}
                  </button>
                ))}
              </div>
            </div>
          )}

          {/* count + formats */}
          <div className="grid grid-cols-2 gap-3">
            <div>
              <div className="mb-1.5 text-[10px] font-bold uppercase tracking-wide text-muted-foreground">{zh ? "数量" : "Count"}</div>
              <input type="number" min={1} max={maxCount} value={count} onChange={(e) => setCount(Math.max(1, Math.min(maxCount, Number(e.target.value) || 1)))} className="w-full rounded-lg border border-border bg-card px-2.5 py-2 text-sm tabular-nums" />
            </div>
            <div>
              <div className="mb-1.5 text-[10px] font-bold uppercase tracking-wide text-muted-foreground">{zh ? "格式" : "Formats"}</div>
              <div className="flex flex-wrap gap-1">
                {(["jsonl", "csv", "xlsx", "parquet"] as Fmt[]).map((f) => (
                  <button key={f} onClick={() => toggleFmt(f)} className={`rounded-md border px-1.5 py-1 text-[10px] font-medium ${formats.includes(f) ? "border-[var(--dara-accent)] bg-[var(--dara-accent)]/10 text-[var(--dara-accent)]" : "border-border text-muted-foreground hover:bg-secondary"}`}>{f}</button>
                ))}
              </div>
            </div>
          </div>

          {mode === "training" && style === "s3eval" ? (
            <div>
              <div className="mb-1.5 text-[10px] font-bold uppercase tracking-wide text-muted-foreground">{zh ? "难度" : "Difficulty"}</div>
              <div className="flex gap-1">
                {(["easy", "medium", "hard"] as const).map((d) => (
                  <button key={d} onClick={() => setExtra(d)} className={`flex-1 rounded-md border px-2 py-1.5 text-[11px] font-medium ${(extra || "medium") === d ? "border-[var(--dara-accent)] bg-[var(--dara-accent)]/10 text-[var(--dara-accent)]" : "border-border text-muted-foreground hover:bg-secondary"}`}>
                    {zh ? ({ easy: "简单", medium: "中等", hard: "困难" }[d]) : d}
                  </button>
                ))}
              </div>
              <div className="mt-1.5 text-[10px] leading-tight text-muted-foreground">{zh ? "使用固定随机种子生成合成表与 SQL，并在隔离数据库中执行取得答案。" : "Generate tables and SQL from a fixed seed and execute each query in an isolated database."}</div>
            </div>
          ) : (
            <div>
              <div className="mb-1.5 text-[10px] font-bold uppercase tracking-wide text-muted-foreground">{zh ? "额外要求(可选)" : "Extra guidance (optional)"}</div>
              <input value={extra} onChange={(e) => setExtra(e.target.value)} placeholder={zh ? "例如:只要英文、加入噪声、覆盖边界情况…" : "e.g. English only, include noise, cover edge cases…"} className="w-full rounded-lg border border-border bg-card px-2.5 py-2 text-sm" />
            </div>
          )}
        </div>

        <div className="border-t border-border p-3">
          <button onClick={run} disabled={!canRun} className="flex w-full items-center justify-center gap-2 rounded-lg bg-[var(--dara-accent)] px-4 py-2.5 text-sm font-black text-[var(--dara-on-accent)] hover:opacity-90 disabled:opacity-40">
            {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Wand2 className="h-4 w-4" />}
            {busy ? (zh ? "合成中…" : "Synthesizing…") : (zh ? "开始合成" : "Synthesize")}
          </button>
        </div>
      </div>

      {/* result column */}
      <div className="min-w-0 flex-1 overflow-auto p-6">
        {busy && (
          <div className="flex h-full flex-col items-center justify-center gap-6 text-muted-foreground">
            <div className="flex items-center gap-2">
              <Wand2 className="h-6 w-6 animate-pulse text-[var(--dara-accent)]" />
              <span role="status" className="text-sm font-semibold text-foreground">{client ? progressLabels[remoteStage][zh ? 0 : 1] : zh ? "正在合成数据…" : "Synthesizing data…"}</span>
            </div>
            {/* live synthesis pipeline */}
            {!client && <div className="flex items-center gap-1">
              {liveStages.map((s, i) => (
                <div key={s} className="flex items-center">
                  <div className={`flex items-center gap-2 rounded-xl border px-3 py-2 transition-all ${i < stageIdx ? "border-emerald-400/40 bg-emerald-400/10 text-emerald-300" : i === stageIdx ? "border-[var(--dara-accent)]/60 bg-[var(--dara-accent)]/10 text-[var(--dara-accent)] " : "border-border text-muted-foreground"}`}>
                    {i < stageIdx ? <CheckCircle2 className="h-4 w-4" /> : i === stageIdx ? <Loader2 className="h-4 w-4 animate-spin" /> : <Circle className="h-4 w-4" />}
                    <span className="text-xs font-medium">{s}</span>
                  </div>
                  {i < liveStages.length - 1 && <div className={`h-px w-6 ${i < stageIdx ? "bg-emerald-400/40" : "bg-secondary"}`} />}
                </div>
              ))}
            </div>}
          </div>
        )}
        {!busy && error && <div className="m-2 rounded-lg border border-red-400/30 bg-red-400/10 p-4 text-sm text-red-300">{error}</div>}
        {!busy && !result && !error && (
          <div className="flex h-full flex-col items-center justify-center gap-3 text-center text-muted-foreground">
            <Wand2 className="h-10 w-10 text-[var(--dara-accent)]" />
            <div className="font-semibold text-foreground">{zh ? "合成 LLM 训练数据 / 科研表格" : "Synthesize LLM training data / research tables"}</div>
            <p className="max-w-md text-sm">{zh ? "使用有权限的数据或一段描述合成样例，可导出 JSONL、CSV、XLSX 与 Parquet。" : "Use authorized data or a text description to create synthetic examples and export JSONL, CSV, XLSX, or Parquet."}</p>
          </div>
        )}
        {!busy && result && (
          <div className="space-y-4">
            {/* summary + downloads */}
            <div className="rounded-2xl border border-border bg-card p-4">
              <div className="flex items-center gap-2">
                <Sparkles className="h-4 w-4 text-[var(--dara-accent)]" />
                <span className="text-sm font-bold">{result.mode === "table" ? (zh ? "科研表格" : "Research table") : `${result.style}`}</span>
                <span className="rounded-full bg-secondary px-2 py-0.5 text-[10px] text-muted-foreground">{result.n_rows} {zh ? "行" : "rows"}</span>
                {result.source && <span className="rounded-full bg-secondary px-2 py-0.5 text-[10px] text-muted-foreground">{result.source === "llm" ? "LLM" : (zh ? "启发式" : "heuristic")}</span>}
              </div>
              {result.archive_id && <p className="mt-2 text-xs text-muted-foreground">{zh ? "账号历史已保存当次文件。" : "This run’s files are saved to your account history."}
                {result.origin && <>{" "}<Link className="underline" to={originPath(result.origin)}>{zh ? "查看原对话" : "View original conversation"}</Link></>}
              </p>}
              {result.legacy_original && <p className="mt-2 text-xs text-muted-foreground">{zh
                ? "正在查看原合成消息。此次旧记录没有保存原版导出文件。"
                : "Viewing the original synthesis message. Archived export files are unavailable for this legacy record."}</p>}
              {result.preview_limited && <p className="mt-2 text-xs text-muted-foreground">{zh
                ? "预览仅展示部分数据，原版下载包含该格式的完整数据。"
                : "The preview is limited. Download the archived file to see all rows."}</p>}
              {!!result.export_errors && Object.entries(result.export_errors).map(([format, problem]) =>
                <p key={format} className="mt-2 text-xs text-muted-foreground">{format.toUpperCase()} · {problem}</p>)}
              {/* stat cards */}
              <div className="mt-3 grid grid-cols-4 gap-2">
                {[
                  { icon: Layers, label: zh ? "行" : "Rows", value: (result.n_rows ?? 0).toLocaleString(), color: "#2DD4BF" },
                  { icon: Table2, label: zh ? "列" : "Columns", value: (result.columns?.length ?? 0), color: "#6366F1" },
                  { icon: Download, label: zh ? "格式" : "Formats", value: (result.files?.length ?? 0), color: "#F59E0B" },
                  { icon: Clock, label: zh ? "耗时" : "Time", value: result.elapsed_ms ? `${(result.elapsed_ms / 1000).toFixed(1)}s` : "—", color: "#EC4899" },
                ].map((s) => (
                  <div key={s.label} className="rounded-xl border border-border bg-white/[0.02] p-2.5">
                    <s.icon className="h-3.5 w-3.5" style={{ color: s.color }} />
                    <div className="mt-1 text-lg font-black tabular-nums text-foreground">{s.value}</div>
                    <div className="text-[9px] uppercase tracking-wide text-muted-foreground">{s.label}</div>
                  </div>
                ))}
              </div>
              {/* difficulty distribution (s3eval) */}
              {result.difficulty_dist && (
                <div className="mt-2 flex items-center gap-1.5 text-[10px] text-muted-foreground">
                  <span className="uppercase tracking-wide text-muted-foreground">{zh ? "难度分布" : "Difficulty"}:</span>
                  {Object.entries(result.difficulty_dist).map(([k, v]) => (
                    <span key={k} className="rounded-full bg-secondary px-2 py-0.5">{k} · {v}</span>
                  ))}
                </div>
              )}
              {(result.files?.length ?? 0) > 0 && (
                <div className="mt-3 flex flex-wrap gap-2">
                  {result.files!.map((f) => (
                    client && result.archive_id && f.sha256 ? <button key={f.file} type="button" className="dara-secondary dara-synthesis-export" onClick={async () => {
                      try {
                        const blob = await client.archivedResearchFile(result.archive_id!, f.format, f.sha256!);
                        const url = URL.createObjectURL(blob);
                        const anchor = document.createElement("a"); anchor.href = url; anchor.download = f.file; anchor.click();
                        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
                      } catch (problem) { setError(String(problem)); }
                    }}>{f.format.toUpperCase()} <Download size={14} /></button> : <a key={f.file} href={f.download_url} download className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--dara-accent)]/30 bg-[var(--dara-accent)]/5 px-3 py-1.5 text-xs font-medium hover:bg-[var(--dara-accent)]/10">
                      {fmtIcon(f.format)} {f.format.toUpperCase()} <Download className="h-3 w-3 text-muted-foreground" />
                    </a>
                  ))}
                </div>
              )}
            </div>
            {/* column schema with type badges */}
            {(result.column_stats?.length ?? 0) > 0 && (
              <div className="rounded-2xl border border-border bg-card p-3">
                <div className="mb-2 text-[10px] font-bold uppercase tracking-wide text-muted-foreground">{zh ? "字段结构" : "Schema"}</div>
                <div className="flex flex-wrap gap-1.5">
                  {result.column_stats!.map((cs) => {
                    const KindIcon = { number: Hash, text: Type, date: Calendar, json: Braces, bool: ToggleLeft }[cs.kind] ?? Type;
                    const kc = { number: "#2DD4BF", text: "#94a3b8", date: "#F59E0B", json: "#6366F1", bool: "#EC4899" }[cs.kind] ?? "#94a3b8";
                    return (
                      <div key={cs.name} className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-white/[0.02] px-2 py-1" title={`${cs.distinct} distinct · ${Math.round(cs.fill * 100)}% filled`}>
                        <KindIcon className="h-3 w-3" style={{ color: kc }} />
                        <span className="text-[11px] font-medium text-foreground">{cs.name}</span>
                        <span className="text-[9px] text-muted-foreground">{cs.distinct}u</span>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
            {/* preview table */}
            {result.preview && result.preview.length > 0 && (
              <div className="overflow-hidden rounded-2xl border border-border">
                <div className="border-b border-border bg-card px-4 py-2 text-[11px] font-bold uppercase tracking-wide text-muted-foreground">{zh ? "预览" : "Preview"} · {zh ? "前" : "first"} {result.preview.length}</div>
                <div className="overflow-x-auto">
                  <table className="w-full text-[11px]">
                    <thead>
                      <tr className="border-b border-border bg-white/[0.02]">
                        {(result.columns || Object.keys(result.preview[0])).map((c) => <th key={c} className="px-3 py-1.5 text-left font-semibold text-foreground">{c}</th>)}
                      </tr>
                    </thead>
                    <tbody>
                      {result.preview.map((row, ri) => (
                        <tr key={ri} className="border-b border-border last:border-0">
                          {(result.columns || Object.keys(result.preview![0])).map((c) => {
                            const v = (row as Record<string, unknown>)[c];
                            const s = v == null ? "" : typeof v === "object" ? JSON.stringify(v) : String(v);
                            return <td key={c} className="dara-synthesis-cell truncate px-3 py-1.5 text-muted-foreground" title={s}>{s}</td>;
                          })}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </div>
        )}
      </div>

      {/* history drawer */}
      {historyOpen && (
        <section aria-label={zh ? "合成历史" : "Synthesis history"} className="absolute right-0 top-12 z-[60] max-h-[70vh] w-80 max-w-full overflow-y-auto rounded-bl-2xl border border-border bg-card p-2 shadow-2xl">
          {client && <>
            <h2 className="px-2 py-1 text-xs font-semibold">{zh ? "账号历史" : "Account history"}</h2>
            {archiveError && <p role="alert" className="px-2 text-xs">{archiveError} <button type="button" className="underline" onClick={() => setArchiveRevision(v => v + 1)}>{zh ? "重试" : "Retry"}</button></p>}
            {!archive && !archiveError && <p role="status" className="px-2 py-2 text-xs">{zh ? "正在读取账号历史…" : "Loading account history…"}</p>}
            {archive?.length === 0 && <p className="px-2 py-2 text-xs text-muted-foreground">{zh ? "暂无账号记录" : "No account runs yet"}</p>}
            {archive?.map(run => <div key={run.id} className="mb-1 flex items-start gap-2 rounded-lg p-2 hover:bg-secondary">
              <div className="min-w-0 flex-1">
                <button type="button" disabled={busy || run.status === "unavailable"} className="text-left"
                  onClick={() => { void openArchive(run); }}><span className="block text-xs font-semibold">{run.label}</span>
                  <span className="text-[10px] text-muted-foreground">
                    {new Date(run.created_at).toLocaleString()} · {archiveLabels[run.status][zh ? 0 : 1]}
                    {run.n_rows != null && ` · ${run.n_rows} ${zh ? "行" : "rows"}`}
                  </span>
                </button>
                {run.error && <p className="text-xs text-muted-foreground">{run.error}</p>}
                {run.origin && run.status !== "ready" && <Link className="block text-xs underline" to={originPath(run.origin)}>{zh ? "查看原对话" : "View original conversation"}</Link>}
              </div>
              <button type="button" aria-label={zh ? "移除历史记录" : "Remove history entry"}
                className="shrink-0 p-1 text-muted-foreground hover:text-red-400" onClick={() => { setRemoveError(""); setRemoving(run); }}>
                <X className="h-4 w-4" />
              </button>
            </div>)}
          </>}
          {client && history.length > 0 && <h2 className="px-2 py-1 text-xs font-semibold">{zh ? "此浏览器的旧记录" : "Legacy records in this browser"}</h2>}
          {!client && history.length === 0 ? (
            <div className="px-2 py-4 text-center text-[11px] text-muted-foreground">{zh ? "暂无历史" : "No history yet"}</div>
          ) : history.map((r) => (
            <div key={r.id} className="group mb-1 flex items-center gap-2 rounded-lg border border-transparent px-2 py-1.5 hover:border-border hover:bg-secondary">
              <button disabled={busy} onClick={async () => {
                setBusy(true); setError(null); setResult(null); setHistoryOpen(false);
                try { setResult(client ? await restoreLegacyResearchResult(client, r.result) : r.result); }
                catch (e) {setError(String(e));} finally {setBusy(false);}
              }} className="min-w-0 flex-1 text-left">
                <div className="truncate text-[11px] font-semibold text-foreground">{r.label}</div>
                <div className="text-[9px] text-muted-foreground">{r.mode} · {r.result.n_rows} rows</div>
                {client && <div className="text-[10px] text-muted-foreground">{r.result.artifact
                  ? (zh ? "可查看原消息 · 无原版文件" : "Original message available · no archived files")
                  : (zh ? "未保存原始结果" : "Original data unavailable")}</div>}
              </button>
              <button onClick={() => deleteRun(r.id)} className="shrink-0 text-muted-foreground opacity-0 hover:text-red-400 group-hover:opacity-100"><X className="h-3.5 w-3.5" /></button>
            </div>
          ))}
        </section>
      )}
      {removing && <Dialog title={zh ? "移除科研历史" : "Remove research history"} close={() => { if (!removeBusy) setRemoving(undefined); }}>
        <div className="dara-dialog-form">
          <p>{zh ? "删除此运行的账号历史和已归档文件？原科研对话会保留。" : "Remove this run’s account history and files? Its original conversation will remain."}</p>
          {removeError && <p role="alert">{removeError}</p>}
          <footer><button type="button" className="dara-secondary" disabled={removeBusy} onClick={() => setRemoving(undefined)}>{zh ? "取消" : "Cancel"}</button>
            <button type="button" className="dara-primary" disabled={removeBusy} onClick={() => { void removeArchive(); }}>{zh ? "确认移除" : "Remove"}</button></footer>
        </div>
      </Dialog>}
    </div>
  );
}
