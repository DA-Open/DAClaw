"""An authored chart must survive real delivery and remain bound to its query."""
import re

import pytest

from harness.runtime.models import result_step, tool_step
from environments.benchmarks.harness_product import dacomp_official as native, demo
from environments.benchmarks.harness_product.dacomp_figure import check_export
from environments.benchmarks.harness_product.dacomp_trajectory import DACompFigureCase
from environments.benchmarks.harness_product.inputs import Case
from environments.benchmarks.harness_product.product import run_case


def test_missing_selection_does_not_promote_a_rendered_chart():
    check_export({}, None, set())
    with pytest.raises(ValueError, match="unbound"):
        check_export({}, None, {"chart.png"})
    with pytest.raises(ValueError, match="unbound"):
        check_export({"chart_export": {"ref": "something"}}, None, set())


@pytest.mark.asyncio
@pytest.mark.browser_bundle
async def test_figure_uses_the_selected_real_chart_not_the_last_render(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    case = Case(native.SUITE, "dacomp-123", "Compare sales by category.",
                data=(("sales.csv", b"category,units\nNorth,7\nSouth,3\n"),))

    def query(ctx):
        return re.findall(r"^query_ref: (\S+)", demo.tool_text(ctx), re.M)[-1]

    def chart(title):
        return lambda ctx: tool_step(("charts.render", {"query_ref": query(ctx), "title": title,
                                                         "chart_type": "bar", "dimension": "category"}))

    def draft(ctx):
        return tool_step(("artifacts.write", {"name": "analysis", "content":
                         "## Question\nSales?\n## Answer\nNorth has more sales.\n"
                         "![Sales by category](chart.png)\n## Evidence\n" + query(ctx)}))

    def submit(ctx):
        text = demo.tool_text(ctx)
        report = re.findall(r"wrote artifact 'analysis' as (art_\w+)", text)[-1]
        first, second = re.findall(r"^chart_ref: (art_\w+)", text, re.M)
        assert first != second
        return result_step("Analysis completed.", {"analysis": report, "chart": first}, [query(ctx)])

    monkeypatch.setattr(demo, "analysis_steps", lambda _, path: [
        tool_step(("data.connect", {"path": path, "name": "sales"})),
        tool_step(("data.query", {"sql": "SELECT category, units FROM sales ORDER BY category"})),
        chart("First selected chart"), chart("Last unselected chart"), draft, submit])
    folder = tmp_path / "product"
    run = await run_case(case, folder, max_calls=8, retries=0, url=None, model_name="script",
                         case_cls=DACompFigureCase, token_budget=145_000)
    assert run["status"] == "delivered", (run.get("runner_error"), run["tasks"][-1]["error"])
    run.update(suite=native.SUITE, case=case.id, solver_request_sha256=native.digest(folder / "solver-request.json"))
    native.save(tmp_path / "run.json", run)
    native.export(case, tmp_path)
    sealed, images = native.sealed(case, tmp_path)
    assert images == {"chart.png"} and (sealed / "chart.png").stat().st_size > 4096
    assert (sealed / f"{case.id}.md").read_bytes() == (folder / "report.md").read_bytes()
    assert not (sealed / "chart.html").exists()
    assert b"<h1>First selected chart</h1>" in (folder / "chart.html").read_bytes()
    original = (folder / "chart.png").read_bytes()
    try:
        (folder / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\nreplaced")
        with pytest.raises(ValueError, match="chart file"):
            native.sealed(case, tmp_path)
    finally:
        (folder / "chart.png").write_bytes(original)
    assert native.sealed(case, tmp_path) == (sealed, images)
