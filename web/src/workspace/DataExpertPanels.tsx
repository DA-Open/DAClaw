import { useEffect, useState } from "react";
import { BarChart3, Database, FileCode, GitBranch, Table2, Upload } from "lucide-react";
import { api } from "../lib/api";
import type { DATableInfo } from "../lib/api";
import { Dialog } from "./components";
import { dataArtifacts, demoQuestion, demoResults, demoSource, demoTable } from "./dataExpert";
import type { DataArtifact, DataSelection } from "./dataExpert";
import "./data-expert.css";

const icons = { lineage: GitBranch, table: Table2, report: FileCode, dashboard: BarChart3 };

export function DataTablePicker({ choose, chooseFile }: { choose: (value: DataSelection) => void; chooseFile: () => void }) {
  const [tables, setTables] = useState<DATableInfo[]>([]);
  const [status, setStatus] = useState<"idle" | "loading" | "ready" | "error">("idle");
  async function load() {
    setStatus("loading");
    try {
      const result = await api.daTables();
      setTables(result.tables);
      setStatus("ready");
    } catch {
      setStatus("error");
    }
  }
  return <div className="dara-data-picker">
    <p>选择数据表</p>
    <button type="button" onClick={() => choose(demoTable)}><Table2 />演示订单表 <small>内置合成</small></button>
    <p>固定示例：{demoQuestion}。</p>
    <button type="button" onClick={chooseFile}><Upload />从本机选择数据表 <small>仅登记文件</small></button>
    <button type="button" onClick={() => { void load(); }} disabled={status === "loading"}><Database />
      {status === "loading" ? "正在读取已连接表…" : "查看已连接表"}
    </button>
    {status === "ready" && (tables.length ? tables.map(table => <button key={table.table} type="button"
      onClick={() => choose({ kind: "catalog", name: table.table })}><Table2 /><span>{table.table}</span></button>)
      : <p>没有已连接的数据表。</p>)}
    {status === "error" && <p role="status">暂时无法读取表目录。可以重试或选择内置演示表。</p>}
  </div>;
}

export function DataProgress({ readyAt }: { readyAt: number }) {
  const [analysis, setAnalysis] = useState(false);
  useEffect(() => {
    const timer = window.setTimeout(() => setAnalysis(true), Math.max(0, readyAt - Date.now() - 650));
    return () => window.clearTimeout(timer);
  }, [readyAt]);
  return <p role="status" className="dara-data-progress">
    {analysis ? "演示 DA · 汇总门店收入与客单价" : "演示 DE · 筛选订单并按门店分组"}
  </p>;
}

export function DataArtifactLinks({ open }: { open: (artifact: DataArtifact) => void }) {
  return <section className="dara-data-artifacts" aria-label="本轮演示产物">
    <h3>本轮产物 <span>内置合成数据</span></h3>
    <div>{(Object.keys(dataArtifacts) as DataArtifact[]).map(key => {
      const Icon = icons[key];
      return <button type="button" key={key} onClick={() => open(key)}><Icon size={18} />{dataArtifacts[key]}</button>;
    })}</div>
  </section>;
}

function resultHtml(dashboard: boolean) {
  const { grouped, rawCount, orders, revenue, average } = demoResults;
  // All interpolations come from the fixed demo fixture and its numeric results.
  const breakdown = grouped.map(row => dashboard
    ? `<li><span>${row.shop}</span><meter min="0" max="${grouped[0].revenue}" value="${row.revenue}"></meter><strong>¥${row.revenue}</strong></li>`
    : `<tr><td>${row.shop}</td><td>${row.orders}</td><td>¥${row.revenue}</td></tr>`).join("");
  return `<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>${dashboard ? "门店收入仪表板" : "门店收入报告"} · 合成演示</title>
<style>
:root{color-scheme:light dark}body{font:16px/1.6 system-ui,sans-serif;max-width:700px;margin:auto;padding:24px}
.metrics{display:grid;gap:8px;grid-template-columns:repeat(auto-fit,minmax(125px,1fr))}.metrics div{border:1px solid GrayText;border-radius:8px;padding:10px}.metrics strong{display:block;font-size:1.45rem}
table{width:100%;border-collapse:collapse;margin-top:16px}th,td{padding:9px;text-align:left;border-bottom:1px solid GrayText}
ul{list-style:none;padding:0}li{display:grid;grid-template-columns:48px 1fr 62px;align-items:center;gap:8px;margin:10px 0}meter{width:100%;height:24px}
</style>
<h1>${dashboard ? "门店收入仪表板" : "门店收入报告"}</h1><p>${demoSource}</p>
<div class="metrics"><div>已完成订单<strong>${orders}</strong></div><div>收入<strong>¥${revenue}</strong></div><div>整体客单价<strong>¥${average.toFixed(2)}</strong></div></div>
<h2>门店收入</h2>${dashboard ? `<ul>${breakdown}</ul>` : `<table><thead><tr><th>门店</th><th>订单数</th><th>收入</th></tr></thead><tbody>${breakdown}</tbody></table>`}
<p>口径：原始 ${rawCount} 条订单，排除取消订单；整体客单价等于完成订单收入除以完成订单数。</p></html>`;
}

export function DataArtifactPreview({ artifact, close }: { artifact: DataArtifact; close: () => void }) {
  const html = artifact === "report" || artifact === "dashboard" ? resultHtml(artifact === "dashboard") : null;
  function download() {
    if (!html) return;
    const url = URL.createObjectURL(new Blob([html], { type: "text/html;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `daraos-demo-${artifact}.html`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  return <Dialog title={dataArtifacts[artifact]} className="dara-data-preview" close={close}>
    <p>{demoSource}</p>
    {artifact === "lineage" && <ol className="dara-lineage" aria-label="演示订单血缘">
      <li><strong>原始订单</strong><span>{demoResults.rawCount} 条订单</span></li>
      <li><strong>DE · 门店汇总表</strong><span>筛选 {demoResults.orders} 条已完成订单，按门店聚合</span></li>
      <li><strong>DA · 收入与客单价</strong><span>以门店汇总表生成报告和仪表板</span></li>
    </ol>}
    {artifact === "table" && <div className="dara-data-grid"><table>
      <caption>门店汇总表</caption><thead><tr><th scope="col">门店</th><th scope="col">订单数</th><th scope="col">收入（元）</th></tr></thead>
      <tbody>{demoResults.grouped.map(row => <tr key={row.shop}><th scope="row">{row.shop}</th><td>{row.orders}</td><td>{row.revenue}</td></tr>)}</tbody>
    </table></div>}
    {html && <><iframe sandbox="" title={dataArtifacts[artifact]} srcDoc={html} /><button type="button" className="dara-secondary" onClick={download}>下载 HTML</button></>}
  </Dialog>;
}
