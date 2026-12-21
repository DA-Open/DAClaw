"""Display projections, distinct from query execution or visual scoring."""
import math
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from harness.results.checkers.analysis_artifacts import ChartRequest, ReportRequest, bind_markdown, render_chart, render_report
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_presentation import check_brief
from harness.tools.connectors.charts import _render_schema

REF = "art_" + "b" * 32


def test_render_schema_retains_business_titles_and_literal_payloads():
    for model in (ChartRequest, ReportRequest):
        schema = _render_schema(model)
        assert "title" in schema["properties"] and "title" not in schema["properties"]["title"]
        assert schema["required"] == model.model_json_schema()["required"]
    field = {
        "title": "Auto-generated label", "default": {"title": "Example"},
        "examples": [{"title": "Quarterly"}], "discriminator": {"mapping": {"title": "#/$defs/Example"}},
    }
    sample = SimpleNamespace(model_json_schema=lambda: {"properties": {"title": dict(field)}})
    assert _render_schema(sample)["properties"]["title"] == {k: v for k, v in field.items() if k != "title"}


def test_chart_parameters_are_selected_once_for_the_task():
    from harness.tools.connectors.charts import CHARTS_RENDER, chart_spec_for_goal

    basic = chart_spec_for_goal(CHARTS_RENDER, "Show a chart")
    combo = chart_spec_for_goal(CHARTS_RENDER, "Compare totals with a dual-axis line")
    density = chart_spec_for_goal(CHARTS_RENDER, "绘制六边形密度图")
    assert "density" not in basic.input_schema["properties"]
    assert "colors" not in basic.input_schema["properties"]
    assert "colors" in combo.input_schema["properties"]
    assert "density" not in combo.input_schema["properties"]
    assert "density" in density.input_schema["properties"]
    assert density is CHARTS_RENDER
    for spec in (basic, combo, density):
        assert "auto-select" in spec.input_schema["properties"]["chart_type"]["description"]
        assert "chart_type" not in spec.input_schema["required"]
    assert chart_spec_for_goal(density, "Show a chart") == basic


def reader(names, numeric, rows):
    record = SimpleNamespace(columns=names, series_numeric_columns=numeric, row_count=len(rows),
                             sql="SELECT * FROM measurements", row_count_capped=False)
    return SimpleNamespace(table=AsyncMock(return_value=QueryTable(REF, record, rows)), use_columns=Mock())


async def chart(evidence, **options):
    rendered = await render_chart(evidence, ChartRequest(query_ref=REF, title="Readings", **options))
    html = rendered.content.decode()
    assert f'data-query-ref="{REF}"' in html
    return json.JSONDecoder().raw_decode(html.rpartition("ch.setOption(")[-1])[0]


@pytest.mark.asyncio
async def test_scatter_keeps_axis_title_below_the_plot_and_preserves_pairs():
    columns = ["Repeat purchase rate (%)", "Sales amount"]
    options = await chart(reader(columns, columns, [["0", "15"], ["8.5", "22"]]), chart_type="scatter")
    axis = options["xAxis"]
    assert axis["name"] == columns[0] and axis["nameLocation"] == "middle"
    assert 20 < axis["nameGap"] < options["grid"]["bottom"]
    assert options["series"][0]["data"] == [[0, 15], [8.5, 22]]


@pytest.mark.asyncio
async def test_hexbin_is_replayable_from_full_query_and_does_not_print_sql():
    pytest.importorskip("matplotlib")
    from harness.results.checkers.density_chart import coordinates
    evidence = reader(["x", "y", "label"], ["x", "y"], [["1", "0", "A"], ["1", "2", "B"], ["4", "4", "C"]])
    request = ChartRequest(query_ref=REF, title="Density", measures=["x", "y"], chart_type="hexbin",
                           source_mode="reference", density={"x_rule": "median", "y_rule": "mean",
                                                            "y_transform": "log1p", "y_places": 2})
    first = await render_chart(evidence, request)
    assert first.content == (await render_chart(evidence, request)).content
    assert b"data:image/png;base64,iVBOR" in first.content
    assert b'SELECT * FROM measurements' not in first.content and REF in first.source_refs
    assert coordinates([1, 1, 4], "none", "median")[1] == 1
    assert coordinates([0, 2, 4], "log1p", "mean")[1] == pytest.approx(math.log(15) / 3)
    with pytest.raises(AnalysisEvidenceError, match="greater than"):
        coordinates([-1, 0], "log1p", "mean")
    with pytest.raises(AnalysisEvidenceError, match="complete"):
        await chart(reader(["x", "y"], ["x", "y"], [["1", ""]]), chart_type="hexbin")


@pytest.mark.asyncio
async def test_placeholder_feedback_is_private_and_actionable():
    from harness.results.checkers.analysis_numbers import CitationProblem, fill_numbers

    ref = NumberReference(label="unused", query_ref=REF, column="score", row=0, period="All")
    with pytest.raises(CitationProblem) as error:
        await fill_numbers(None, "{{needed}}", [ref, ref])
    assert "needed" not in str(error.value) and "unused" not in str(error.value)
    hint = error.value.write_hint
    assert "missing: needed" in hint and "unused: unused" in hint and "duplicate: unused" in hint


@pytest.mark.asyncio
async def test_combined_series_keep_order_values_units_and_colors():
    reader_ = reader(["region", "small", "large", "days"], ["small", "large", "days"],
                     [["West", "25", "75", "2"], ["East", "60", "40", "5"]])
    settings = dict(chart_type="stacked_bar_line", measures=["large", "small", "days"],
                    colors=["#112233", "#665544", "#aabbee"])
    option = await chart(reader_, **settings)
    assert option["xAxis"]["data"] == ["West", "East"]
    bars = option["series"][:2]
    assert [b["data"] for b in bars] == [[75, 40], [25, 60]]
    assert bars[0]["stack"] == bars[1]["stack"] and all(b["yAxisIndex"] == 0 for b in bars)
    line = option["series"][2]
    assert (line["type"], line["yAxisIndex"], line["data"]) == ("line", 1, [2, 5])
    assert line["lineStyle"]["color"] == settings["colors"][-1]
    assert [s["itemStyle"]["color"] for s in option["series"]] == settings["colors"]
    with pytest.raises(AnalysisEvidenceError, match="one hex color"):
        await chart(reader_, **{**settings, "colors": ["#112233"]})
    with pytest.raises(AnalysisEvidenceError, match="ordered measures"):
        await chart(reader_, chart_type="stacked_bar_line", measures=["small", "large"])
    with pytest.raises(AnalysisEvidenceError, match="nonnegative"):
        await chart(reader(["region", "a", "b"], ["a", "b"], [["A", "1", "-1"]]),
                    chart_type="stacked_bar", measures=["a", "b"])


@pytest.mark.asyncio
async def test_categories_and_negative_values_never_imply_composition():
    evidence = reader(["period", "net", "orders"], ["net", "orders"], [["001", "-12", "4"], ["003", "8", "3"]])
    option = await chart(evidence, measures=["net"])
    assert option["xAxis"]["data"] == ["001", "003"]
    series, = option["series"]
    assert series["type"] == "bar" and series["data"] == [-12, 8]
    evidence.use_columns.assert_called_once_with(REF, ["net"])
    with pytest.raises(AnalysisEvidenceError, match="one additive"):
        await chart(evidence, chart_type="pie")
    with pytest.raises(AnalysisEvidenceError, match="negative"):
        await chart(evidence, chart_type="pie", measures=["net"])
    slices = (await chart(evidence, chart_type="pie", measures=["orders"]))["series"][0]["data"]
    assert slices == [{"name": "001", "value": 4}, {"name": "003", "value": 3}]


@pytest.mark.asyncio
async def test_ambiguous_axes_missing_pairs_and_reversed_time_are_not_silent():
    evidence = reader(["period", "site", "volume"], ["volume"],
                      [["2025-01", "A", "10"], ["2025-01", "B", "9"]])
    with pytest.raises(AnalysisEvidenceError, match="uniquely"):
        await chart(evidence, dimension="period")
    assert (await chart(evidence))["xAxis"]["data"] == ["A", "B"]
    reversed_time = reader(["period", "net"], ["net"], [["2025-02", "7"], ["2025-01", "2"]])
    with pytest.raises(AnalysisEvidenceError, match="chronologically"):
        await chart(reversed_time, chart_type="line")
    with pytest.raises(AnalysisEvidenceError, match="complete"):
        await chart(reader(["a", "b"], ["a", "b"], [["3", ""], ["1", "0"]]), chart_type="scatter")
    thermal = reader(["site", "day", "temperature"], ["temperature"], [["N", "Mon", "-9"], ["S", "Mon", "-1"]])
    assert (await chart(thermal, chart_type="heatmap"))["visualMap"]["min"] == -9


async def report(evidence, **properties):
    request = ReportRequest(title="Readings", sections=[{"type": "table", "query_ref": REF, **properties}])
    return (await render_report(evidence, request)).content.decode()


@pytest.mark.asyncio
async def test_monthly_change_is_group_local_and_does_not_bridge_missing_months():
    rows = [["A", "2026-01", "kg", "3.0"], ["B", "2026-01", "kg", "6.5"],
            ["A", "2025-12", "kg", "0"], ["B", "2025-11", "kg", "8"], ["B", "2026-02", "kg", "5.2"]]
    evidence = reader(["area", "period", "unit", "mass"], ["mass"], rows)
    html = await report(evidence, baseline="previous")
    assert "<td>3.0</td><td>2025-12</td><td>0</td><td>3.0</td><td>—</td>" in html
    assert "<td>6.5</td><td>2025-12</td><td>—</td><td>—</td><td>—</td>" in html
    assert "<td>5.2</td><td>2026-01</td><td>6.5</td><td>-1.3</td><td>-20.00</td>" in html
    fixed = await report(evidence, baseline="2025-11")
    assert "<td>6.5</td><td>2025-11</td><td>8</td><td>-1.5</td><td>-18.75</td>" in fixed
    assert all(len(row) == 4 for row in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize(("values", "baseline", "reason"), [
    ([["2025-02", "kg", "2"], ["2025-02", "kg", "4"]], "previous", "one row"),
    ([["2025-02", "kg", "2"], ["2025-03", "g", "4"]], "previous", "consistent unit"),
    ([["2025-13", "g", "2"]], "previous", "monthly"),
    ([["2025-02", "kg", "2"]], "2025-01", "baseline month"),
])
async def test_comparison_rejects_ambiguous_or_wrong_basis(values, baseline, reason):
    evidence = reader(["period", "unit", "amount"], ["amount"], values)
    with pytest.raises(AnalysisEvidenceError, match=reason):
        await report(evidence, baseline=baseline)


@pytest.mark.asyncio
async def test_projection_after_the_preview_cutoff_is_present_and_bound():
    evidence = reader(["name", "private_detail", "qty"], ["qty"], [[str(i), "omit", str(i + 1)] for i in range(103)])
    html = await report(evidence, columns=["name", "qty"])
    assert 'data-source-columns="0,2"' in html and 'data-rows="103"' in html
    assert "<td>102</td><td>103</td>" in html and "<td>omit</td>" not in html
    with pytest.raises(AnalysisEvidenceError, match="distinct"):
        await report(evidence, headings={"qty": "name"})


@pytest.mark.asyncio
async def test_explicit_units_are_checked_before_publication():
    evidence = reader(["period", "unit", "mass"], ["mass"], [["2025-03", "kg", "3.1"]])
    evidence.task = SimpleNamespace(goal="Report the mass.")
    cell = NumberReference(label="mass", query_ref=REF, column="mass", row=0, period="2025-03")
    text = "## Answer\n2025-03 **{{mass}}** 公斤"
    assert "3.1<!--" in await bind_markdown(evidence, text, [cell])
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await bind_markdown(evidence, text.replace("公斤", "g"), [cell])
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await bind_markdown(evidence, text.replace("2025-03", "2025-02"), [cell])


def test_numbered_answers_need_actual_report_cells_or_limitations():
    goal = "Analysis report\n1. January result?\n2. February result?"
    marker = {"column": "net", "row": 0, "query_ref": REF, "period": "2025-01", "label": "amount"}
    answer = "1. January total 3<!-- da-ref: " + json.dumps(marker) + " -->."
    selection = dict(report=True, chart=False, embedded=False, shown={(REF, "net", 0)})
    with pytest.raises(AnalysisEvidenceError, match="every numbered question"):
        check_brief(goal, answer, **selection)
    with pytest.raises(AnalysisEvidenceError, match="explicit limitation"):
        check_brief(goal, answer + "\n2. See table.", **selection)
    check_brief(goal, answer + "\n2. No data for February.", **selection)
    with pytest.raises(AnalysisEvidenceError, match="cited measure"):
        check_brief(goal, answer + "\n2. No data.", **(selection | {"shown": {(REF, "net", 1)}}))
    with pytest.raises(AnalysisEvidenceError, match="missing_attachment"):
        check_brief(goal, "See the accompanying HTML table.", **(selection | {"report": False}))


@pytest.mark.asyncio
async def test_missing_months_duplicate_heatmap_coordinates_and_unusable_pies():
    series = reader(["period", "items"], ["items"], [["2026-01", "4"], ["2026-03", "6"]])
    assert (await chart(series))["series"][0]["type"] == "bar"
    with pytest.raises(AnalysisEvidenceError, match="missing calendar"):
        await chart(series, chart_type="line")
    grid = reader(["x", "y", "z"], ["z"], [["A", "B", "1"], ["A", "B", "2"]])
    with pytest.raises(AnalysisEvidenceError, match="uniquely"):
        await chart(grid, chart_type="heatmap")
    for cells in [["0", "0"], ["8", ""]]:
        pie = reader(["area", "net"], ["net"], [["East", cells[0]], ["West", cells[1]]])
        with pytest.raises(AnalysisEvidenceError, match="all-zero"):
            await chart(pie, chart_type="pie")


@pytest.mark.asyncio
async def test_no_silent_table_truncation_or_markup_injection():
    evidence = reader(["name", "volume"], ["volume"], [["A", "1"]] * 10001)
    with pytest.raises(AnalysisEvidenceError, match="20000 cells"):
        await report(evidence)
    evidence = reader(["name", "volume"], ["volume"], [["</script><div>sample", "2"]])
    # Long category labels are placed on the vertical axis of a horizontal bar.
    assert (await chart(evidence))["yAxis"]["data"] == ["</script><div>sample"]
    rendered = await render_chart(evidence, ChartRequest(query_ref=REF, title="Readings"))
    assert b"</script><div>sample" not in rendered.content
    assert b"\\u003c/script\\u003e" in rendered.content
    html = await report(evidence)
    assert "<td>&lt;/script&gt;&lt;div&gt;sample</td>" in html
    for kind in ("line", "pie", "heatmap", "scatter"):
        probe = "</script><div>sample"
        if kind == "heatmap":
            grid = reader(["site", "region", "amount"], ["amount"], [[probe, "East", "3"]])
        elif kind == "scatter":
            grid = reader([probe, "amount"], [probe, "amount"], [["1", "3"]])
        else:
            grid = evidence
        escaped = await render_chart(grid, ChartRequest(query_ref=REF, title=probe, chart_type=kind))
        assert probe.encode() not in escaped.content
        assert b"<h1>&lt;/script&gt;&lt;div&gt;sample</h1>" in escaped.content
        assert b"\\u003c/script\\u003e" in escaped.content


@pytest.mark.asyncio
async def test_nonpositive_base_keeps_change_but_omits_relative_rate():
    evidence = reader(["period", "unit", "net"], ["net"], [["2026-01", "元", "-5"], ["2026-02", "元", "-9"]])
    html = await report(evidence, baseline="previous")
    assert "<td>-5</td><td>-4</td><td>—</td>" in html
    assert "-4 元 vs 2026-01" in html


def test_numbered_calculations_and_explicit_html_requests_without_question_marks():
    goal = "请生成 HTML 报告\n1. 计算年均能源消耗\n2. 比较每月用量"
    selection = dict(report=True, chart=False, embedded=False, shown=set())
    with pytest.raises(AnalysisEvidenceError, match="missing_attachment"):
        check_brief(goal, "摘要", **(selection | {"report": False}))
    with pytest.raises(AnalysisEvidenceError, match="every numbered question"):
        check_brief(goal, "1. 缺少年初观测值", **selection)
    with pytest.raises(AnalysisEvidenceError, match="explicit limitation"):
        check_brief(goal, "1. 缺少\n2. 无法", **selection)
    check_brief(goal, "1. 缺少年初观测值\n2. 无法识别月份", **selection)
    check_brief("1. Load a source\n2. Use tables", "Summary", **selection)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["bar", "bar_line"])
async def test_composite_categories_keep_one_label_per_observation(kind):
    labels = [f"North district | Retail branch {i} | Yearly subscription" for i in range(10)]
    rows = [[s, str(i), str(2*i)] for i, s in enumerate(labels)]
    result = reader(["branch", "orders", "cost"], ["orders", "cost"], rows)
    option = await chart(result, chart_type=kind, dimension="branch", measures=["orders", "cost"])
    axis = option["xAxis"]
    assert axis["data"] == labels
    assert axis["axisLabel"]["interval"] == 0 and axis["axisLabel"]["overflow"] == "break"
    assert option["series"][1]["data"] == [2*i for i in range(10)]


@pytest.mark.asyncio
async def test_labelled_axes_preserve_measures_and_are_optional_for_old_receipts():
    from harness.results.checkers.analysis_artifacts import _chart_renderer_version, _check_chart_renderer_version
    from harness.tools.connectors.charts import CHARTS_RENDER, chart_spec_for_goal

    values = reader(["route", "day", "night", "delay"], ["day", "night", "delay"],
                    [["West", "25", "75", "2"], ["East", "60", "40", "5"]])
    axes = {"x": "Route", "left": "Share (%)", "right": "Delay (min)", "legend": "Shift", "rotation": 90}
    settings = dict(chart_type="stacked_bar_line", measures=["day", "night", "delay"])
    option = await chart(values, axes=axes, **settings)
    assert option["xAxis"]["name"] == "Route" and option["xAxis"]["axisLabel"]["rotate"] == 90
    assert [a["name"] for a in option["yAxis"]] == ["Share (%)", "Delay (min)"]
    assert option["graphic"][0]["style"]["text"] == "Shift"
    assert option["xAxis"]["data"] == ["West", "East"]
    assert [s["yAxisIndex"] for s in option["series"]] == [0, 0, 1]
    assert "axes" in chart_spec_for_goal(CHARTS_RENDER, "dual-axis").input_schema["properties"]
    assert "ChartAxes" not in chart_spec_for_goal(CHARTS_RENDER, "plot total").input_schema.get("$defs", {})
    request = ChartRequest(query_ref=REF, title="Delays", **settings)
    version = _chart_renderer_version()
    receipt = SimpleNamespace(data={"renderer_version": version})
    assert _check_chart_renderer_version(receipt, request) == version
    with pytest.raises(AnalysisEvidenceError, match="version"):
        _check_chart_renderer_version(receipt, ChartRequest(query_ref=REF, title="Delays", axes=axes, **settings))
    with pytest.raises(AnalysisEvidenceError, match="dual axes"):
        await chart(values, **settings, axes={**axes, "right": None})
    with pytest.raises(ValueError):
        ChartRequest(query_ref=REF, title="Delays", axes={**axes, "legend": "value 2000"}, **settings)


@pytest.mark.asyncio
async def test_scatter_labels_are_sparse_and_bound_to_the_same_row():
    data = reader(["x", "label", "y"], ["x", "y"], [["2", "North", "-1"], ["8", "", "5"]])
    option = await chart(data, chart_type="scatter", dimension="label")
    points = option["series"][0]["data"]
    assert points[0]["value"] == [2, -1] and points[0]["name"] == "North"
    assert points[1] == [8, 5]
    for label in ("North", "<img>", " "):
        with pytest.raises(AnalysisEvidenceError):
            await chart(reader(["label", "x", "y"], ["x", "y"], [["North", "2", "1"], [label, "5", "0"]]),
                        chart_type="scatter", dimension="label")


@pytest.mark.asyncio
async def test_interval_chart_validates_point_bounds_and_label():
    measures = ["effect", "low", "high"]
    table = reader(["name", *measures], measures, [["East", "-2", "-4", "-1"], ["West", "3", "0", "4"]])
    option = await chart(table, chart_type="interval", dimension="name", measures=measures)
    assert option["yAxis"]["data"] == ["East", "West"]
    assert option["series"][0]["data"] == [[-2, 0], [3, 1]]
    assert option["series"][1]["data"] == [[-4, 0], [-1, 0]]
    for bounds in (["0", "1", "2"], ["1", "2", "0"], ["1", "", "3"]):
        with pytest.raises(AnalysisEvidenceError):
            await chart(reader(["name", *measures], measures, [["East", *bounds]]),
                        chart_type="interval", dimension="name", measures=measures)


@pytest.mark.asyncio
async def test_label_only_selected_scatter_rows_without_changing_source_or_pairs():
    rows = [[str(i), "Group " + chr(65 + i), str(i - 5)] for i in range(10)]
    data = reader(["x", "group", "y"], ["x", "y"], rows)
    option = await chart(data, chart_type="scatter", dimension="group", label_rows=[1, 7])
    points = option["series"][0]["data"]
    assert len(points) == 10 and points[0] == [0, -5]
    assert points[1]["name"] == "Group B" and points[7]["value"] == [7, 2]
    assert rows[0][1] == "Group A"
    adjacent = reader(["label", "x", "y"], ["x", "y"],
                      [["Alpha", "1", "10"], ["Beta", "1", "10.1"], ["Other", "0", "0"]])
    nearby = await chart(adjacent, chart_type="scatter", dimension="label", label_rows=[0, 1])
    a, b, _ = nearby["series"][0]["data"]
    assert a["label"]["position"] != b["label"]["position"]
    for indices in ([1, 1], [10]):
        with pytest.raises(AnalysisEvidenceError, match="label_rows"):
            await chart(data, chart_type="scatter", dimension="group", label_rows=indices)
    with pytest.raises(AnalysisEvidenceError, match="label_rows"):
        await chart(data, chart_type="line", dimension="group", label_rows=[2])
