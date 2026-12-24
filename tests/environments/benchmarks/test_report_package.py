"""Observe the selected delivery over the shared Worker and published HTML route."""
import asyncio
import json
import re

from environments.benchmarks.harness_product import demo
from environments.benchmarks.harness_product.inputs import normalize
from environments.benchmarks.harness_product.product import digest, run_case
from harness.runtime.models import result_step, tool_step


def _script(case, path):
    def refs(ctx):
        return re.findall(r"^query_ref: (\S+)", demo.tool_text(ctx), re.M)

    def latest(ctx, kind):
        return re.findall(rf"^{kind}_ref: (art_[a-f0-9]+)", demo.tool_text(ctx), re.M)[-1]

    def chart(ctx):
        return tool_step(("charts.render", {"query_ref": refs(ctx)[0], "title": "各月准时送达量",
                                            "measures": ["准时送达量"], "collapse_sql": True}))

    def submit(ctx):
        markdown = re.findall(r"wrote artifact.+? as (art_[a-f0-9]+)", demo.tool_text(ctx))[-1]
        step = result_step("分析已完成。", {"analysis": markdown, "chart": latest(ctx, "chart"),
                                         "report": latest(ctx, "report")}, refs(ctx))
        if any(check.id == "analysis_time_evidence" for check in ctx.acceptance.checks):
            step.candidate.time_intent = "recompute"
        return step

    def write(ctx, repair=False):
        counts, shares = refs(ctx)
        cells = [{"label": label, "query_ref": ref, "column": column, "row": 2, "period": "2026-03"}
                 for ref, label, column in [(counts, "on_time", "准时送达量"), (shares, "share", "准时率")]]
        sections = [
            {"type": "narrative", "text": "## 准时送达量\n比较各月准时送达件数与上月的变化。"},
            {"type": "chart", "chart_ref": latest(ctx, "chart")},
            {"type": "table", "query_ref": counts, "columns": ["period", "unit", "准时送达量"], "baseline": "previous"},
        ]
        if repair:
            hint, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_preflight"]
            assert "report_coverage" in hint and "item 2" in hint
            sections.extend([{"type": "narrative", "text": "## 准时率\n按月比较占比变化。"},
                             {"type": "table", "query_ref": shares, "baseline": "previous"}])
        report = ("reports.render", {"title": "配送月报", "language": "zh", "layout": "overview", "sections": sections})
        if repair:
            return tool_step(report)
        body = ("## Question\n" + case.question + "\n## Answer\n1. 2026-03 准时送达 {{on_time}} 件。\n"
                "2. 2026-03 准时率为 {{share}}%。详见 HTML 报告。\n## Evidence\n" + counts + "\n" + shares)
        return tool_step(("artifacts.write", {"name": "analysis", "content": body, "number_refs": cells}), report)

    return [tool_step(("data.connect", {"path": path, "name": "shipments"})),
            tool_step(("data.query", {"sql": "SELECT period, '件' AS unit, on_time AS 准时送达量, total FROM shipments ORDER BY period"}),
                      ("data.query", {"sql": "SELECT period, '%' AS unit, round(100.0 * on_time / total, 2) AS 准时率 "
                                             "FROM shipments ORDER BY period"})),
            chart, write, submit, lambda ctx: write(ctx, True), submit]


def test_only_the_corrected_report_covers_both_questions(tmp_path, monkeypatch):
    source = tmp_path / "shipments.csv"
    source.write_bytes(b"period,on_time,total\n2026-02,24,40\n2026-03,36,48\n2026-01,20,25\n")
    question = ("请给出 HTML 报告和准时量趋势图，各项均列出每月数据和环比。\n"
                "1. 三月准时送达多少件？\n2. 三月准时占比是多少？")
    case = normalize("dacomp-da", {"task_id": "deliveries", "question": question, "files": [source.name]}, tmp_path)
    monkeypatch.setattr(demo, "analysis_steps", _script)
    out = tmp_path / "product"
    result = asyncio.run(run_case(case, out, max_calls=8, retries=0, url=None, model_name="scripted", token_budget=96_000))
    assert result["status"] == "delivered", result["tasks"][-1].get("error")
    assert result["adapter_calls"] == 7
    published = (out / "answer.txt").read_text(encoding="utf8")
    assert "准时送达 36 件" in published and "准时率为 75.0%" in published
    markdown = (out / "report.md").read_text(encoding="utf8")
    files = {entry["kind"]: entry for entry in result["receipt"]["attachments"]}
    assert set(files) == {"chart", "report"} and len(list(out.glob("*.html"))) == 2
    options = []
    for kind, entry in files.items():
        content = (out / entry["file"]).read_bytes()
        assert entry["status"] == "archived" and entry["sha256"] == digest(content)
        html = content.decode()
        for ref in entry["query_refs"]:
            assert ref in markdown and f'data-query-ref="{ref}"' in html
        options.append(json.JSONDecoder().raw_decode(html.rpartition("ch.setOption(")[-1])[0])
        if kind == "report":
            assert len(entry["query_refs"]) == 2
            assert f'data-chart-ref="{files["chart"]["ref"]}"' in html
            assert "<td>36</td><td>2026-02</td><td>24</td><td>12</td><td>50.00</td>" in html
            assert "比 2026-02 增加 12 件" in html and "比 2026-02 增加 15.0 个百分点" in html
            assert "变化（百分点）" in html and "<td>75.0</td><td>2026-02</td><td>60.0</td><td>15.0</td>" in html
    assert options[0] == options[1]
    assert options[0]["xAxis"]["data"] == ["2026-01", "2026-02", "2026-03"]
    series, = options[0]["series"]
    assert series["label"]["show"] and not series["smooth"]
    assert (series["type"], series["name"], series["data"]) == ("line", "准时送达量", [20, 24, 36])
