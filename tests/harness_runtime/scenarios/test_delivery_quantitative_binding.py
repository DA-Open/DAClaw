"""Synthetic row, column and unit swaps on the shared numeric and publication paths."""
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import native_data, product
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.results.checkers.analysis_presentation import chart_projection
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from .test_analysis_delivery import draft
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_w5_da1_analysis import outlet, query_rows


class Ledger:
    def __init__(self, keys, measures, rows):
        self.data = QueryTable("local", SimpleNamespace(columns=keys + measures, series_numeric_columns=measures), rows)

    async def table(self, ref):
        assert ref == self.data.ref
        return self.data

    async def valid_query_tables(self):
        return [self.data]

    def use_columns(self, ref, columns):
        assert ref == self.data.ref and set(columns) <= set(self.data.record.series_numeric_columns)

    def cite(self, row, column):
        period = self.data.rows[row][self.data.columns.index("period")]
        ref = NumberReference(**outlet("n", self.data.ref, column, row, period))
        return f"{self.data.number(ref)}<!-- da-ref: {ref.model_dump_json()} -->"


@pytest.mark.asyncio
@pytest.mark.parametrize("unit,correct,wrong", [
    ("%", "percent", "pp"), ("pp", "percentage points", "%"), ("个百分点", "pp", "％"),
    ("ratio", "", "%"), ("%", "％", "个百分点"), ("kg", "公斤", "g"),
])
@pytest.mark.parametrize("cited", [True, False])
async def test_subscription_rate_or_weight_keeps_declared_unit(unit, correct, wrong, cited):
    reader = Ledger(["period", "unit"], ["change"], [["2025-01", unit, "0.4"]])
    value = reader.cite(0, "change") if cited else "0.4"
    assert await verify_numbers(reader, f"January: {value} {correct}") == ["local"]
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await verify_numbers(reader, f"January: {value} {wrong}")


@pytest.mark.asyncio
async def test_unit_symbols_cannot_hide_codes_or_bare_numbers():
    reader = Ledger(["sku", "period"], ["qty"], [["PP04", "now", "5"], ["PP05", "now", "7"]])
    cited = reader.cite(0, "qty")
    assert await verify_numbers(reader, f"SKU PP04: {cited}") == ["local"]
    for label in ("4", "4 pp", "USD4", "FY2020"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(reader, f"SKU PP04: {cited}, {label}: {reader.cite(1, 'qty')}")
    for text in (f"SKU PP05: {cited}", f"4 pp: {cited}", f"4: {cited}"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(reader, text)


@pytest.mark.asyncio
async def test_hardware_throughput_identity_and_comparisons():
    reader = Ledger(["device_id", "period"], ["jobs"], [
        ["RL08", "2025-03", "21"], ["RL08", "2025-04", "36"], ["TN32", "2025-04", "44"],
    ])
    march, april, other = (reader.cite(i, "jobs") for i in range(3))
    for line in (f"March {march}; April {other}", f"Device ID RL08: March {march}; April {april}",
                 f"Device ID RL08: March {march}; Device ID TN32: April {other}"):
        assert await verify_numbers(reader, line) == ["local"]
    for line in (f"Device ID RL08: March {march}; April {other}",
                 f"Device ID RL08: March {march}; Device ID TN32: April {april}",
                 f"Device ID RL08: April {march}; March {april}", f"36: March {march}; April {april}"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(reader, line)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["swap", "unit_swap", "device", "missing_ref"])
async def test_lab_table_needs_the_matching_measure_and_identifier(bad):
    reader = Ledger(["device_id", "period"], ["passed", "tested"], [
        ["NORTH", "spring", "17", "30"], ["SOUTH", "spring", "19", "24"],
    ])
    passed, tested = reader.cite(0, "passed"), reader.cite(0, "tested")
    header = "| device_id | passed | tested |\n|---|---|---|\n"
    assert await verify_numbers(reader, header + f"| NORTH | {passed} | {tested} |") == ["local"]
    assert await verify_numbers(reader, "NORTH") == []
    generic = "| Location | Count | Total |\n|---|---|---|\n"
    assert await verify_numbers(reader, generic + f"| Laboratory | {passed} | {tested} |") == ["local"]
    assert await verify_numbers(reader, f"Measurements {passed} and {tested} are correlated.") == ["local"]
    wrong = {"swap": f"| NORTH | {tested} | {passed} |",
             "unit_swap": f"| NORTH | {tested} 件 | {passed} 件 |",
             "device": f"| SOUTH | {passed} | {tested} |",
             "missing_ref": f"| NORTH | {passed} | 30 |"}
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(reader, header + wrong[bad])


def mixed_units():
    return Ledger(["period", "unit", "pct_unit", "ratio_unit"], ["mass", "pct", "ratio"],
                  [["today", "kg", "%", "ratio", "9", "14", "0.14"]])


@pytest.mark.asyncio
@pytest.mark.parametrize("units,valid", [
    (("kg", "%", ""), True), (("kg", "kg", ""), False),
    (("kg", "%", "%"), False), (("%", "%", ""), False),
])
async def test_measure_units_are_local_to_the_cited_column(units, valid):
    reader = mixed_units()
    text = ", ".join(f"**{reader.cite(0, col)}** {unit}"
                     for col, unit in zip(("mass", "pct", "ratio"), units, strict=True))
    if valid:
        assert await verify_numbers(reader, text) == ["local"]
    else:
        with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
            await verify_numbers(reader, text)


@pytest.mark.asyncio
@pytest.mark.parametrize("companion", ["", "unspecified"])
async def test_never_infer_scale_from_numeric_column_name(companion):
    reader = Ledger(["period", "unit", "pct_unit"], ["mass", "pct"], [["today", "kg", companion, "9", "14"]])
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await verify_numbers(reader, f"{reader.cite(0, 'pct')}%")


def test_chart_cannot_label_both_mass_and_share_as_kg():
    table = mixed_units().data
    assert chart_projection(table, "bar", "period", ["mass"])[-1] == "kg"
    assert chart_projection(table, "bar", "period", ["pct"])[-1] == "%"
    with pytest.raises(AnalysisEvidenceError, match="split"):
        chart_projection(table, "bar", "period", ["mass", "pct"])


@pytest.mark.asyncio
@pytest.mark.parametrize("field,separator", [
    ("Device ID", "; "), ("Device ID", ", "), ("Device ID", " vs "), ("设备编号", "，"), ("设备编号", "与"), ("", "，"),
])
async def test_comparison_keeps_original_offsets_and_row_scope(field, separator):
    reader = Ledger(["device_id", "period"], ["jobs"], [["RL08", "now", "21"], ["TN32", "now", "44"]])
    a, b = reader.cite(0, "jobs"), reader.cite(1, "jobs")
    line = f"{field} RL08: **{a}**{separator}{field} TN32：**{b}**"
    assert await verify_numbers(reader, line) == ["local"]
    with pytest.raises(AnalysisEvidenceError, match=f"column {line.index('TN32') + 1}:"):
        await verify_numbers(reader, line.replace("TN32", "RL08"))
    with pytest.raises(AnalysisEvidenceError, match=f"column {len(line) + 2}:"):
        await verify_numbers(reader, line + " 91 kg")


@pytest.mark.asyncio
async def test_only_proved_text_identifier_can_end_a_numeric_code_scope():
    reader = Ledger(["device_id", "period"], ["jobs"], [["RL08", "now", "21"], ["乙厂", "now", "44"]])
    line = f"Device ID RL08: {reader.cite(0, 'jobs')}，设备编号 乙厂：{reader.cite(1, 'jobs')}"
    assert await verify_numbers(reader, line) == ["local"]
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(reader, line.replace("乙厂", "汇总"))
    with pytest.raises(AnalysisEvidenceError, match="identifier_mismatch"):
        await verify_numbers(reader, line + f" and {reader.cite(0, 'jobs')}")


@pytest.mark.asyncio
@pytest.mark.parametrize("field,identifier,other", [("Device ID", "NORTH", "SOUTH"), ("设备编号", "甲厂", "乙厂")])
async def test_exact_identifier_remains_bound(field, identifier, other):
    reader = Ledger(["device_id", "period"], ["jobs"], [[identifier, "now", "21"], [other, "now", "44"]])
    header = "| device_id | jobs |\n|---|---|\n"
    assert await verify_numbers(reader, header + f"| {identifier} | {reader.cite(0, 'jobs')} |") == ["local"]
    with pytest.raises(AnalysisEvidenceError, match="identifier_mismatch"):
        await verify_numbers(reader, header + f"| {other} | {reader.cite(0, 'jobs')} |")
    line = f"{field} {identifier}: {reader.cite(0, 'jobs')}, {field} {other}: {reader.cite(1, 'jobs')}"
    assert await verify_numbers(reader, line) == ["local"]
    with pytest.raises(AnalysisEvidenceError, match="identifier_mismatch"):
        await verify_numbers(reader, line.replace(other, identifier))
    assert await verify_numbers(reader, f"{field} summary: {reader.cite(1, 'jobs')}") == ["local"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["none", "swapped", "unit", "manual", "bold", "mixed"])
async def test_worker_rechecks_evidence_before_publishing(tmp_path, fault):
    binding, feedback = [], []
    rate = fault in {"unit", "mixed"}
    data = (b"period,unit,change\n2025-04,pp,3.5\n" if rate else
            b"period,received,returned\n2025-04,38,7\n")
    goal = "Report the change in percentage points." if rate else "Tabulate received and returned units for April."

    if fault == "mixed":
        data = b"period,unit,change,change_unit,mass\n2025-04,kg,3.5,pp,14\n"
        goal = "Report the change in percentage points and mass in kg."

    def write(ctx, repair=False):
        ref, = query_refs(ctx)
        row, = query_rows(ctx, ref)
        if fault == "mixed":
            refs = [outlet(col, ref, col, 0, row[0]) for col in ("mass", "change")]
            return tool_step(draft("April {{mass}} kg, {{change}}" + (" pp" if repair else " kg"), ref,
                                   number_refs=refs))
        if rate:
            return tool_step(draft("April {{d}}" + (" pp" if repair else "%"), ref,
                                   number_refs=[outlet("d", ref, "change", 0, row[0])]))
        order = ["received", "returned"]
        if not repair and fault in {"swapped", "manual", "bold"}:
            order.reverse()
        refs = [outlet(key, ref, col, 0, row[0]) for key, col in zip(("x", "y"), order)]
        text = "| received | returned |\n|---|---|\n| {{x}} | {{y}} |"
        if fault == "bold":
            text = text.replace("{{x}} | {{y}}", "**{{x}}** | **{{y}}**")
        if fault == "manual" and not repair:
            for item in refs:
                col = ["period", "received", "returned"].index(item["column"])
                label = "{{" + item["label"] + "}}"
                text = text.replace(label, row[col] + "<!-- da-ref: " + NumberReference(**item).model_dump_json() + " -->")
            return tool_step(draft(text, ref))
        return tool_step(draft(text, ref, number_refs=refs))

    def submit(ctx):
        step = result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))
        return step.model_copy(update={"candidate": step.candidate.model_copy(update={"time_intent": "recompute"})})

    def respond(ctx):
        if "wrote artifact" in tool_texts(ctx)[-1]:
            return submit(ctx)
        return repair(ctx)

    def repair(ctx):
        if fault == "manual":
            message, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_preflight"]
        else:
            message = tool_texts(ctx)[-1]
        feedback.append(message)
        assert ("unit_mismatch" if rate else "column_mismatch") in message
        return write(ctx, True)

    script = [lambda _: tool_step(("data.connect", {"path": binding[0]["path"], "name": "events"})),
              tool_step(("data.query", {"sql": "SELECT * FROM events"})), write, respond]
    if fault == "manual":
        script.append(repair)
    script.append(submit)
    model = product.RecordingModel(ScriptedModelAdapter(script), native_data.LIMITS.max_model_calls, ())
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    output = await native_data._project(runtime.resolve(), model, goal, [("events.csv", data)], binding)
    print(f"{fault} verified={output['verified']} calls={len(output['model_calls'])} published={output['answer']!r}")
    assert output["verified"], output["task"]["error"]
    assert len(output["model_calls"]) == {"none": 4, "manual": 6}.get(fault, 5)
    if fault != "none":
        message, = feedback
        assert "da-ref:" not in message
    expected = {"bold": "| **38** | **7** |", "unit": "3.5 pp", "mixed": "14 kg, 3.5 pp"}
    assert expected.get(fault, "| 38 | 7 |") in output["answer"]
