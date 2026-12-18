import { useId, useState, type ReactNode } from "react";
import { ArrowUpRight, BookOpen, ChevronDown, Globe, LoaderCircle, Search } from "lucide-react";
import type { SearchTrace } from "./harnessClient";
import { searchLink } from "./harnessSearchLink";
import "./harness-search-trace.css";

const phases = {
  searching: "正在搜索", reading: "正在读取网页", summarizing: "正在整理依据",
  complete: "查看搜索过程", failed: "搜索未完成",
};
const sourceStates = {
  found: "仅摘要", reading: "读取中", read: "已读", snapshot: "快照", failed: "读取失败",
};

export function HarnessSearchTrace({ trace, ended, children }: {
  trace: SearchTrace; ended?: "failed" | "cancelled" | "succeeded"; children?: ReactNode;
}) {
  const id = useId();
  const [expanded, setExpanded] = useState(!ended);
  let label = phases[trace.phase === "complete" ? "summarizing" : trace.phase];
  if (ended === "cancelled") label = "搜索已停止";
  else if (ended) label = ended === "failed" || trace.phase === "failed" ? phases.failed : phases.complete;
  const sources = trace.sources.flatMap(item => {
    const url = searchLink(item.url);
    return url ? [{...item, url}] : [];
  });
  const queries = [...new Set(trace.queries.map(value => value.trim()).filter(Boolean))];
  const goal = Array.from(queries[0] ?? "");
  const sites = new Set(sources.map(({ url }) => url.hostname)).size;
  const pages = new Set(sources.filter(item => item.status === "read").map(({ url }) => url.href)).size;
  const snapshots = sources.filter(item => item.status === "snapshot").length;
  const unavailable = ended && ended !== "cancelled" && !pages && !snapshots;
  const count = sources.length ? ` · ${sources.length} 个来源` : ended ? " · 未获得可核实来源" : "";
  return <section className="dara-search-trace" aria-label="网页搜索过程">
    <button type="button" className="dara-search-toggle" aria-controls={id} aria-expanded={expanded}
      onClick={() => setExpanded(value => !value)}>
      {ended ? <Globe size={15} /> : <LoaderCircle className="dara-search-spinner" size={15} />}
      <span aria-live="polite" aria-atomic="true">{label}{count}</span>
      <ChevronDown size={14} />
    </button>
    <div id={id} hidden={!expanded} className="dara-search-details">
      {queries.length > 0 && <div className="dara-search-goal" aria-label="检索目标">
        核对「<bdi>{goal.slice(0, 48).join("")}{goal.length > 48 && "…"}</bdi>」的相关信息
      </div>}
      {(queries.length > 0 || sites > 0) && <div className="dara-search-step">
        <Search size={15}/>{sites ? `已找到 ${sites} 个网站` : "搜索关键词"}
      </div>}
      {queries.length > 0 && <ul className="dara-search-queries" aria-label="已用关键词">
        {queries.map(query => <li key={query}><bdi>{query}</bdi></li>)}
      </ul>}
      {sources.length > 0 && <div className="dara-search-step">
        <BookOpen size={15}/>{unavailable ? "未读到网页正文，摘要仅供参考"
          : snapshots && !pages ? `已获取 ${snapshots} 份数据快照` : `已读取 ${pages} 个页面`}
      </div>}
      {sources.length > 0 && <ol className="dara-search-sources" aria-label="网页来源">
        {sources.map(({title, url, status}, index) =>
          <li key={url.href + index}>
            <a href={url.href} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">
              <span><bdi>{title.trim() || url.hostname}</bdi><ArrowUpRight size={13}/></span>
              {title.trim() && <small>{url.hostname}</small>}
            </a>
            <span className="dara-search-source-state" data-status={status}>
              {ended && status === "reading" ? "未读完" : sourceStates[status]}
            </span>
          </li>)}
      </ol>}
      {!sources.length && !queries.length && ended && <p>没有可展示的搜索记录。</p>}
      {children}
    </div>
  </section>;
}
