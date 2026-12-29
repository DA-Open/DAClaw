"""Use only generated rows. Observe the published reply before the input adapter strips it."""
import json
import re
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import native_data, product
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from .test_analysis_delivery import draft
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_w5_da1_analysis import outlet, query_rows


@pytest.mark.asyncio
@pytest.mark.parametrize("case,field,first,second", [
    ("stock", "sku", "0086.ZX", "0086.RT"),
    ("device", "device_id", "DX052", "DX053"),
    ("hyphen", "product_code", "PX-5060123456", "PX-5060123457"),
    ("product", "product_code", "PX031.JV", "PX031.KR"),
    ("wrong_product", "product_code", "PX031.JV", "PX031.KR"),
    ("wrong_row", "device_id", "DX052", "DX053"),
    ("name_only", "sku", "0086.ZX", "0086.RT"),
    ("padded", "sku", "00086", "00087"),
])
async def test_identifier_from_query_to_scoring_input(tmp_path, monkeypatch, case, field, first, second):
    source = f"{field},name,period,units\n{second},Valve,current,13\n{first},Valve,current,42\n".encode()
    goal = f"Give the full {field} and units for the highest stock row."
    if case == "name_only":
        goal = "Give only the product name for the highest stock row."
    binding, trace = [], {}
    read = native_data.published_reply_text

    async def observe(api, endpoint, reply, ref):
        trace["published"] = reply["text"]
        return await read(api, endpoint, reply, ref)

    monkeypatch.setattr(native_data, "published_reply_text", observe)

    def connect(ctx):
        return tool_step(("data.connect", {"path": binding[0]["path"], "name": "stock"}))

    def write(ctx, retry=False):
        ref, = query_refs(ctx)
        rows = query_rows(ctx, ref)
        index = max(range(len(rows)), key=lambda i: int(rows[i][-1]))
        code, name, period, units = rows[index]
        trace["selected"] = rows[index]
        if case == "name_only":
            trace["draft"] = name
            return tool_step(draft(name, ref))
        if not retry and case in {"wrong_row", "wrong_product"}:
            code = rows[1 - index][0]
        prefix = {"device": "Device ID ", "wrong_row": "Device ID ", "padded": "SKU "}.get(case, "")
        text = prefix + code + ": {{units}}"
        if not retry and case in {"product", "wrong_product"}:
            text = "Product " + code + " has {{units}} units."
        trace["revision" if retry else "draft"] = text
        return tool_step(draft(text, ref, number_refs=[outlet("units", ref, "units", index, period)]))

    def submit(ctx):
        if "wrote artifact" not in tool_texts(ctx)[-1]:
            trace["revision_feedback"] = tool_texts(ctx)[-1].partition("\naction:")[0]
            return result_step("No verified write.")
        result = result_step("Stock checked.", {"analysis": written_artifact(ctx)}, query_refs(ctx))
        return result.model_copy(update={"candidate": result.candidate.model_copy(update={"time_intent": "recompute"})})

    def respond(ctx):
        receipt = tool_texts(ctx)[-1]
        if "wrote artifact" in receipt:
            return submit(ctx)
        trace["feedback"] = receipt.partition("\naction:")[0]
        if "suffix" in receipt or "same row" in receipt:
            return write(ctx, retry=True)
        return result_step("No verified write.")

    model = product.RecordingModel(ScriptedModelAdapter([
        connect, tool_step(("data.query", {"sql": "SELECT * FROM stock ORDER BY units"})),
        write, respond, submit, result_step("No verified write."),
    ]), native_data.LIMITS.max_model_calls, ())
    root = tmp_path / "runtime"
    root.mkdir()
    result = await native_data._project(root.resolve(), model, goal, [("stock.csv", source)], binding,
                                        query_columns=(field, "name", "period", "units"))
    trace.update(case=case, calls=len(result["model_calls"]), verified=result["verified"],
                 score_input=result["answer"] if result["verified"] else None)
    print(json.dumps(trace, ensure_ascii=False))
    assert result["verified"], trace
    assert f"{first},Valve,current,42" in result["query_component"]["csv"]
    assert trace["published"].strip() == result["answer"]
    if case == "name_only":
        assert result["answer"] == "Valve"
    else:
        assert first in result["answer"] and second not in result["answer"]
        assert re.search(r"\b42\b", result["answer"])
    if case == "product":
        assert trace["published"].strip() == f"Product {first} has 42 units."
    if case in {"wrong_row", "wrong_product"}:
        assert second in trace["draft"] and first in trace["revision"]
        assert len(result["model_calls"]) == 5
    else:
        assert len(result["model_calls"]) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("field,label,printed", [
    ("sku", "0086", "0086"), ("sku", "42", "SKU 42"), ("sku", "2019", "SKU 2019"),
    ("sku", "USD42", "SKU USD42"), ("sku", "KG42", "SKU KG42"), ("sku", "0086.ZX", "0086.ZX kg"),
    ("sku", "0086.ZX", "0086.ZX%"), ("sku", "0086.ZX", "0086"),
    ("notes", "DX052", "Device ID DX052"), ("device_id", "DX052", "Device ID DX053"),
    ("device_id", "DX052", "Device ID DX052.TX"), ("sku", "00086", "SKU 00087"),
    ("device_id", "DX052", "SKU DX052"), ("sku", "00086", "SKU 00042"),
    ("sku", "0086.ZX", "SKU 0042.ZX"), ("sku", "0086.ZX", "0042.ZX"),
    ("product_code", "PX-5060123456", "PX-5060123457"), ("product_code", "PX-42", "PX_42"),
])
async def test_identifier_cannot_replace_quantity_or_cross_rows(field, label, printed):
    metadata = SimpleNamespace(columns=[field, "period", "units"], series_numeric_columns=["units"])
    table = QueryTable("current", metadata, [[label, "now", "42"], ["DX053", "now", "13"]])

    if "42" in printed and label in {"00086", "0086.ZX"}:
        # The wrong code's digits happen to equal the only available measure.
        table = QueryTable("current", metadata, table.rows[:1])

    class Reader:
        async def table(self, ref):
            return table

        async def valid_query_tables(self):
            return [table]

        def use_columns(self, ref, columns):
            pass

    cell = NumberReference(**outlet("n", "current", "units", 0, "now"))
    citation = f"42<!-- da-ref: {cell.model_dump_json()} -->"
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(Reader(), f"{printed}: {citation}")


@pytest.mark.asyncio
@pytest.mark.parametrize("text,valid", [
    ("SKU AB012", True), ("Chosen SKU: AB012.", True), ("Device ID: DX052", True),
    ("SKU: DX052", False), ("Device ID AB012", False), ("Device ID: DX052.TX", False),
    ("Selected product code PX031.JV.", True), ("Selected product code PX031.", False),
    ("设备编号: DX052", True), ("设备编号: AB012", False),
])
async def test_cited_identifier_matches_its_field(text, valid):
    fields = ["item_sku", "device_id", "product_code", "period", "units"]
    metadata = SimpleNamespace(columns=fields, series_numeric_columns=["units"])
    table = QueryTable("current", metadata, [["AB012", "DX052", "PX031.JV", "now", "42"]])

    class Reader:
        async def table(self, ref):
            return table

        async def valid_query_tables(self):
            return [table]

        def use_columns(self, ref, columns):
            assert columns == ["units"]

    cell = NumberReference(**outlet("n", "current", "units", 0, "now"))
    line = f"{text}: 42<!-- da-ref: {cell.model_dump_json()} -->"
    if valid:
        assert await verify_numbers(Reader(), line) == ["current"]
    else:
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(Reader(), line)
