"""Final output selection through the shared Worker, with synthetic inputs."""
import json

import pytest

from harness.results.checkers.analysis_artifacts import _answer_figures, markdown_answer
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError
from harness.runtime.models import result_step, tool_step

from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, written_artifact
from .test_w5_da1_analysis import rendered_ref, tool_texts


def setup_queries(tmp_path):
    source = tmp_path / "sales.csv"
    source.write_text("region,units\nEast,0\nWest,87\nWest,87\n", encoding="utf-8")
    return source, [
        tool_step(("data.connect", {"path": str(source), "name": "sales"})),
        tool_step(("data.query", {"sql": "SELECT region AS period, count(*) AS units FROM sales GROUP BY 1 ORDER BY 1"})),
        tool_step(("data.query", {"sql": "SELECT region AS period, sum(units) AS units FROM sales GROUP BY 1 ORDER BY 1",
                                  "full_csv": True})),
    ]


def draft(answer, ref, **args):
    return ("artifacts.write", {"name": "analysis", "content":
            f"## Question\nUnits?\n## Answer\n{answer}\n## Evidence\n{ref}", **args})


def cell(ref, **changes):
    return {"query_ref": ref, "label": "west", "row": 1, "column": "units", "period": "West"} | changes


def test_chart_examples_and_evidence_do_not_publish_drafts():
    ref = "art_" + "a" * 32
    image = f"![Chart](artifact:{ref})"
    example = f"## Question\n{image}\n## Answer\n~~~\n{image}\n~~~\n<!--\n{image}\n-->\n## Evidence\n{image}"
    assert list(_answer_figures(example)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["selected", "bound", "missing_query", "foreign", "missing_primary"])
async def test_only_selected_figures_are_published_and_require_all_sources(tmp_path, case):
    source, script = setup_queries(tmp_path)
    figures = []

    def chart(index, title):
        return lambda ctx: tool_step(("charts.render", {"query_ref": query_refs(ctx)[index], "title": title}))

    def write(ctx):
        for text in tool_texts(ctx):
            figures.extend(line.removeprefix("chart_ref: ") for line in text.splitlines() if line.startswith("chart_ref: "))
        assert len(figures) == 3
        embeds = [line.removeprefix("markdown_embed: ") for text in tool_texts(ctx)
                  for line in text.splitlines() if line.startswith("markdown_embed: ")]
        assert embeds == [f"![Chart](artifact:{ref})" for ref in figures]
        extra = embeds[2] if case != "foreign" else "![Chart](artifact:art_" + "f" * 32 + ")"
        return tool_step(draft(f"Totals\n{extra}\nCounts\n{embeds[0]}\n{extra}", query_refs(ctx)[0]))

    def submit(ctx):
        refs = query_refs(ctx)
        if case == "missing_primary":
            return result_step("Ready.", {"analysis": written_artifact(ctx)}, refs)
        if case == "missing_query":
            refs = refs[:1]
        elif case == "bound":
            refs = ["@outputs"]
        return result_step("Ready.", {"analysis": written_artifact(ctx), "chart": figures[0]}, refs)

    script.extend([chart(0, "Counts"), chart(1, "Draft"), chart(1, "Totals"), write, submit])
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal="Report units and counts by region.",
                                          required=["analysis"], model_calls=len(script))
    checks = {check.id: check for check in verdict.checks}
    if case in {"selected", "bound"}:
        assert task.status == "succeeded", verdict
        assert checks["chart_provenance"].evidence_refs == [figures[2], figures[0]]
        assert len(checks["delivery_evidence"].evidence_refs) == 2
    elif case == "foreign":
        assert task.status == "failed"
        assert "markdown_embed" in checks["chart_provenance"].detail
    elif case == "missing_primary":
        assert task.status == "failed"
        assert "[missing_attachment]" in checks["report_numbers"].detail
    else:
        assert task.status == "failed"
        assert "[unsubmitted_query]" in checks["delivery_evidence"].detail


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["csv", "answer", "chart", "report", "embedded", "full_csv"])
async def test_only_final_dependencies_can_be_submitted(tmp_path, kind):
    source, script = setup_queries(tmp_path)
    goal = "Report units by region."
    if kind == "csv":
        goal += '\nCSV output schema: {"columns":["period","units"],"nonempty":["units"]}'
    if kind == "full_csv":
        goal = "Use full_csv=true to export the final CSV."
    required = ["analysis"]
    if kind in {"chart", "embedded"}:
        script.append(lambda ctx: tool_step(("charts.render", {"query_ref": query_refs(ctx)[1], "title": "Units"})))
    if kind in {"embedded", "report"}:
        script.append(lambda ctx: tool_step(("reports.render", {"title": "Sales", "sections": [
            {"type": "chart", "chart_ref": rendered_ref(ctx, "chart")} if kind == "embedded"
            else {"type": "table", "query_ref": query_refs(ctx)[1]}]})))
        required.append("report")
    elif kind == "chart":
        required.append("chart")

    def write(ctx):
        first, final = query_refs(ctx)
        value = "174<!-- da-ref: " + json.dumps(cell(final)) + " -->" if kind == "answer" else "See table."
        evidence = "See receipt." if kind == "full_csv" else final if kind == "csv" else first
        return tool_step(draft(value, evidence))

    def submit(ctx, repair=False):
        first, final = query_refs(ctx)
        outputs = {"analysis": written_artifact(ctx)} | {key: rendered_ref(ctx, key) for key in required[1:]}
        if repair:
            feedback, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_preflight"]
            cause = "[full_csv_required]" if kind == "full_csv" else "[unsubmitted_query]"
            assert cause in feedback and final in feedback and "174<!--" not in feedback
        corrected = [final] if kind in {"csv", "full_csv"} else [first, final]
        return result_step("Ready.", outputs, corrected if repair else [first])

    script.extend([write, submit, lambda ctx: submit(ctx, repair=True)])
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal=goal, required=required, model_calls=len(script))
    assert task.status == "succeeded", verdict
    assert task.usage.model_calls == len(script)
    assert task.usage.tool_calls == len(script) - 2
    checks = {check.id: check for check in verdict.checks}
    delivered = checks["delivery_evidence"]
    assert delivered.status == "passed"
    assert set(delivered.evidence_refs) == set(checks["query_evidence"].evidence_refs)
    if kind == "embedded":
        assert not checks["chart_provenance"].evidence_refs


@pytest.mark.asyncio
async def test_structured_write_binds_answer_values_and_keeps_choice_plain(tmp_path):
    source, script = setup_queries(tmp_path)

    def write(ctx):
        final = query_refs(ctx)[1]
        return tool_step(draft("B\nEast {{east}}, West **{{west}}**.", final,
                               number_refs=[cell(final), cell(final, label="east", row=0, period="East")]))

    def submit(ctx):
        return result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx)[1:])

    script.extend([write, submit])
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal="Report units.", required=["analysis"],
                                          model_calls=len(script))
    assert task.status == "succeeded", verdict
    assert task.usage.model_calls == len(script)
    numbers = next(check for check in verdict.checks if check.id == "report_numbers")
    assert numbers.evidence_refs == next(c for c in verdict.checks if c.id == "query_evidence").evidence_refs


@pytest.mark.asyncio
async def test_single_embedded_chart_is_verified_on_output_binding(tmp_path):
    source, script = setup_queries(tmp_path)

    def write(ctx):
        embed, = [line.removeprefix("markdown_embed: ") for text in tool_texts(ctx)
                  for line in text.splitlines() if line.startswith("markdown_embed: ")]
        return tool_step(draft("Counts\n" + embed, query_refs(ctx)[0]))

    script = [*script[:2], lambda ctx: tool_step(("charts.render", {"query_ref": query_refs(ctx)[0],
                                                                    "title": "Counts"})), write,
              lambda ctx: result_step("Ready.", {"analysis": written_artifact(ctx)}, ["@outputs"])]
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal="Report counts by region.",
                                          required=["analysis"], model_calls=len(script))
    assert task.status == "succeeded", verdict
    check, = [c for c in verdict.checks if c.id == "chart_provenance"]
    assert len(check.evidence_refs) == 1


def test_visible_subheadings_stay_in_the_checked_answer():
    text = "## Answer\r\nSummary\r\n### Changes\r\n87\r\n~~~sql\r\n## Evidence\r\n~~~\r\n## Findings\r\n174\r\n"
    assert markdown_answer(text + "## Evidence\r\nSQL") == text.split("\r\n", 1)[1]
    with pytest.raises(AnalysisEvidenceError, match="only one"):
        markdown_answer(text + "## Answer\nOther")


@pytest.mark.asyncio
async def test_final_rejection_retains_the_binding_failure_without_budget_for_retry(tmp_path):
    source, script = setup_queries(tmp_path)
    script.extend([
        lambda ctx: tool_step(draft("Choice B", query_refs(ctx)[1])),
        lambda ctx: result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx)[:1]),
    ])
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal="Report the choice.", required=["analysis"],
                                          model_calls=len(script))
    assert task.status == "failed" and task.usage.model_calls == len(script)
    checks = {check.id: check for check in verdict.checks}
    assert checks["report_numbers"].status == "passed"
    assert checks["delivery_evidence"].status == "failed"
    assert "[unsubmitted_query]" in checks["delivery_evidence"].detail


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["derived", "mixed", "empty", "tampered", "csv", "retry"])
async def test_only_explicit_current_report_can_derive_query_receipts(tmp_path, case):
    source, script = setup_queries(tmp_path)
    observed = []

    def write(ctx):
        first, final = query_refs(ctx)
        observed.extend((first, final))
        if case == "empty":
            return tool_step(draft("Not measured.", "See records."))
        if case == "tampered":
            return tool_step(draft("West 999999.", final))
        return tool_step(draft("West {{west}}.", final, number_refs=[cell(final)]))

    def submit(ctx):
        refs = ["@outputs", observed[0]] if case == "mixed" else ["@outputs"]
        return result_step("Ready.", {"analysis": written_artifact(ctx)}, refs)

    script.append(write)
    if case == "retry":
        script.append(lambda ctx: result_step("Ready.", {"analysis": written_artifact(ctx)}, observed[:1]))
    script.append(submit)
    goal = "Use full_csv=true to export the final CSV." if case == "csv" else "Report the unit total."
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal=goal, required=["analysis"],
                                          model_calls=len(script))
    checks = {c.id: c for c in verdict.checks}
    if case in {"derived", "retry"}:
        assert task.status == "succeeded", verdict
        for name in ("evidence_refs", "query_evidence", "delivery_evidence"):
            assert checks[name].evidence_refs == observed[1:]
        assert task.usage.model_calls == len(script)
    else:
        assert task.status == "failed"
        assert checks["report_numbers" if case == "tampered" else "query_evidence"].status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign", [False, True])
async def test_single_csv_uses_verified_support_without_exporting_it(tmp_path, foreign):
    source, script = setup_queries(tmp_path)
    seen = []

    def write(ctx):
        seen.extend(query_refs(ctx))
        support = "art_" + "c" * 32 if foreign else seen[0]
        return tool_step(draft("Regional totals.", f"Checks query {support}. Export query {seen[1]}."))

    script.extend([write, lambda ctx: result_step("Ready.", {"analysis": written_artifact(ctx)}, [seen[1]])])
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal="Use full_csv=true to export results.",
                                          required=["analysis"], model_calls=len(script), capability="data_analysis@5")
    checks = {c.id: c for c in verdict.checks}
    if foreign:
        assert task.status == "failed" and checks["report_numbers"].status == "failed"
    else:
        assert task.status == "succeeded", verdict
        assert checks["query_evidence"].evidence_refs == [seen[1]]
        assert checks["supporting_queries"].evidence_refs == [seen[0]]
        assert set(checks["delivery_evidence"].evidence_refs) == set(seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["chart", "evidence", "foreign", "csv", "forged", "mixed"])
async def test_current_main_completes_only_verified_report_sources(tmp_path, case):
    source, script = setup_queries(tmp_path)
    seen = []
    script.append(tool_step(("data.query", {"sql": "SELECT count(*) AS scratch FROM sales"})))
    script.append(lambda ctx: tool_step(("charts.render", {"query_ref": query_refs(ctx)[1], "title": "Units"})))

    def write(ctx):
        seen.extend(query_refs(ctx))
        if case == "evidence":
            return tool_step(draft("Regional comparison.", seen[0]))
        return tool_step(draft("West {{west}}.", seen[0], number_refs=[cell(seen[0])]))

    def submit(ctx):
        refs = [seen[1] if case == "evidence" else seen[0]]
        if case in {"foreign", "mixed"}:
            refs.append("@outputs" if case == "mixed" else "art_" + "f" * 32)
        summary = "Units 999999." if case == "forged" else "Done."
        return result_step(summary, {"analysis": written_artifact(ctx), "chart": rendered_ref(ctx, "chart")}, refs)

    script.extend([write, submit])
    goal = "Use full_csv=true to export results." if case == "csv" else "Compare regional volumes."
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal=goal, required=["analysis"],
                                          model_calls=len(script), capability="data_analysis@5")
    checks = {c.id: c for c in verdict.checks}
    if case in {"chart", "evidence"}:
        assert task.status == "succeeded", verdict
        for key in ("query_evidence", "delivery_evidence", "evidence_refs"):
            assert set(checks[key].evidence_refs) == set(seen[:2])
        assert "auto" in checks["delivery_evidence"].detail
        assert task.usage.model_calls == len(script)
    else:
        assert task.status == "failed"
        assert checks["query_evidence" if case in {"foreign", "mixed"} else "report_numbers"].status == "failed"


@pytest.mark.asyncio
async def test_locked_stratified_contrast_reaches_report_and_interval_chart(tmp_path):
    pytest.importorskip("scipy")
    source = tmp_path / "routes.csv"
    source.write_text("route,band,trial,delay\n" + "".join(
        f"r{i},{i // 4},{i % 4 // 2},{i % 4}\n" for i in range(8)), encoding="utf-8")

    def write(ctx):
        ref, = query_refs(ctx)
        assert "scenario_total_gap" in tool_texts(ctx)[-2]
        return tool_step(draft("Adjusted difference {{gap}}.", ref, number_refs=[
            dict(label="gap", query_ref=ref, column="adjusted_gap", row=0, period="trial")]))

    def chart(ctx):
        ref, = query_refs(ctx)
        return tool_step(("charts.render", dict(query_ref=ref, chart_type="interval", title="Delay differences",
                                                dimension="period", measures=["adjusted_gap", "lower95", "upper95"])))

    def submit(ctx):
        return result_step("Done.", {"analysis": written_artifact(ctx), "chart": rendered_ref(ctx, "chart")},
                           ["@outputs"])

    script = [
        tool_step(("data.connect", {"path": str(source), "name": "routes"})),
        tool_step(("data.query", {"sql": "SELECT * FROM routes ORDER BY route",
                                   "science": dict(method="stratified", key="route", group="band",
                                                   target="delay", features=["trial"], uptake=.25,
                                                   significant_digits=5)})),
        chart, write, submit,
    ]
    task, verdict, outputs = await run_analysis(tmp_path, source, script, goal="Compare delays across routes.",
                                               required=["analysis", "chart"], model_calls=len(script),
                                               capability="data_analysis@5")
    assert task.status == "succeeded", verdict
    assert 'data-chart-type="interval"' in outputs["chart_provenance"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["complete", "partial", "derive", "retry"])
async def test_worker_readonly_receipts_follow_executed_queries(tmp_path, mode):
    source, script = setup_queries(tmp_path)
    script.extend(tool_step(("data.query", {"sql": sql})) for sql in (
        "FROM sales SELECT region AS period, units",
        "(SELECT region AS period, units FROM sales)",
        "VALUES ('test', 1)",
    ))
    used = []

    def write(ctx):
        refs = query_refs(ctx)
        assert len(refs) == 5
        used.extend([refs[0], *refs[2:]])
        return tool_step(draft("West {{west}}.", " ".join(used), number_refs=[cell(used[0])]))

    def submit(ctx):
        refs = {"complete": used, "partial": used[:1], "derive": ["@outputs"], "retry": used}[mode]
        return result_step("Done.", {"analysis": written_artifact(ctx)}, refs)

    script.append(write)
    foreign = "art_" + "f" * 32
    if mode == "retry":
        script.append(lambda ctx: result_step("Done.", {"analysis": written_artifact(ctx)}, [*used, foreign]))
    script.append(submit)
    from harness.results.verifier import capture_query_checks

    with capture_query_checks() as trace:
        task, verdict, _ = await run_analysis(tmp_path, source, script, goal="Compare regional volumes.",
                                              required=["analysis"], model_calls=len(script),
                                              capability="data_analysis@5")
    assert task.status == "succeeded", [c.detail for c in verdict.checks if c.status == "failed"]
    if mode == "retry":
        assert [x["stage"] for x in trace] == ["preflight", "final"]
        assert [x["reason"] for x in trace[0]["queries"] if x["reason"]] == ["not_returned"]
        assert foreign not in json.dumps(trace)
    else:
        assert len(trace) == 1 and trace[0]["stage"] == "final"
    assert trace[-1]["binding_matches"]
    assert trace[-1]["auto"] == (mode == "partial")
    assert trace[-1]["added"] == {"partial": 3, "derive": 4}.get(mode, 0)
    rows = trace[-1]["queries"]
    assert {x["sql_form"] for x in rows} == {"select", "from", "parenthesized", "values"}
    assert all("evidence" in x["sources"] and not x["reason"] for x in rows)
    assert sum(x["binding"] == "completed" for x in rows) == (3 if mode == "partial" else 0)
    assert "sales" not in json.dumps(trace) and not any(ref in json.dumps(trace) for ref in used)
    checks = {c.id: c for c in verdict.checks}
    for name in ("query_evidence", "delivery_evidence"):
        assert set(checks[name].evidence_refs) == set(used)
    assert task.usage.model_calls == len(script)


@pytest.mark.asyncio
async def test_decision_review_and_pilot_through_worker(tmp_path):
    pytest.importorskip("scipy")
    source = tmp_path / "routes.csv"
    source.write_text("route,band,trial,delay\n" + "".join(
        f"r{i},{i // 4},{i % 4 // 2},{i % 4}\n" for i in range(8)), encoding="utf-8")

    def compare(ctx):
        assert any(m.get("kind") == "analysis_plan" and "Decision review:" in m.get("content", "")
                   for m in ctx.messages)
        return tool_step(("data.query", {"sql": "SELECT * FROM routes ORDER BY route",
                         "science": dict(method="stratified", key="route", group="band", target="delay",
                                         features=["trial"], diagnostics=True, uptake=.25)}))

    def write(ctx):
        ref = query_refs(ctx)[-1]
        assert "scenario_adverse_gap" in tool_texts(ctx)[-1]
        return tool_step(draft("Pilot scenario {{gap}}. Association only.", ref, number_refs=[
            dict(label="gap", query_ref=ref, column="scenario_total_gap", row=0, period="trial")]))

    script = [
        tool_step(("data.connect", {"path": str(source), "name": "routes"})),
        tool_step(("data.query", {"sql": "SELECT band AS period, avg(delay) AS mean_delay FROM routes GROUP BY 1"}),
                  text="[goals 1,2]"),
        compare, write, lambda ctx: result_step("Done.", {"analysis": written_artifact(ctx)}, ["@outputs"]),
    ]
    goal = "Compare monthly adoption effects; recommend which programs to invest in."
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal=goal, required=["analysis"],
                                          model_calls=12, total_tokens=150000, capability="data_analysis@5")
    assert task.status == "succeeded", verdict
    assert len(next(c for c in verdict.checks if c.id == "query_evidence").evidence_refs) == 1
