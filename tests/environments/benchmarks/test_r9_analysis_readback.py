"""Grade the published analysis and the current tables it actually cites."""
import json
import re

import pytest

from environments.benchmarks.harness_product import demo, extended_data, native_data, product
from harness.dialogue import Dialogue
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


LONG_ANSWER = "乙" * 5500 + "终局结论。"


@pytest.mark.asyncio
@pytest.mark.parametrize("memory", [False, True])
async def test_table_uses_current_citations_even_with_later_matching_query(tmp_path, monkeypatch, memory):
    monkeypatch.setenv("DARA_EVAL_PRODUCT_FEATURES", json.dumps({"flags": {"main_memory_lookup": memory}}))
    binding = []
    answer = "The table is ready." if memory else LONG_ANSWER

    def citations(ctx):
        return re.findall(r"^query_ref: (\S+)", demo.tool_text(ctx), re.M)[:2]

    def write(ctx):
        evidence = "\n".join(citations(ctx))
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown",
                         "content": f"## Answer\n{answer}\n\n## Evidence\n{evidence}\n"}))

    def submit(ctx):
        artifact, = re.findall(r"wrote artifact.+? as (art_[a-f0-9]+)", demo.tool_text(ctx))
        step = result_step("Table ready.", {"analysis": artifact}, citations(ctx))
        return step.model_copy(update={"candidate": step.candidate.model_copy(update={"time_intent": "recompute"})})

    model = product.RecordingModel(ScriptedModelAdapter([
        lambda _: tool_step(("data.connect", {"path": binding[0]["path"], "name": "ledger"})),
        tool_step(("data.query", {"sql": "SELECT seats FROM ledger ORDER BY seats"})),
        tool_step(("data.query", {"sql": "SELECT SUM(seats) AS total FROM ledger"})),
        tool_step(("data.query", {"sql": "SELECT seats FROM ledger WHERE seats = 7"})),
        write, submit,
    ]), 8, ())
    root = tmp_path / "runtime"
    root.mkdir()
    result = await native_data._project(root.resolve(), model, "List the seats and compute the total.",
                                        [("ledger.csv", b"seats\n2\n7\n")], binding, query_columns=("seats",))
    assert result["verified"], result["task"]["error"]
    component = result["query_component"]
    assert component.get("csv", "").splitlines() == ["seats", "2", "7"]
    assert component["cited_in_verified_reply"]
    assert result["answer"] == answer
    assert sum(route.endswith("/view") for route in result["routes"]) == int(answer == LONG_ANSWER)


@pytest.mark.asyncio
@pytest.mark.parametrize("issue", ["failed", "stale", "mismatched", "historical", "failed_and_stale"])
async def test_unconfirmed_query_is_not_a_candidate(tmp_path, monkeypatch, issue):
    async def record(*args):
        task = await product.record_task(*args)
        verdict, = task["verification"]
        query = next(check for check in verdict["checks"] if check["id"] == "query_evidence")
        if issue == "failed":
            verdict["status"] = "failed"
        elif issue == "stale":
            verdict["result_ref"] = "art_" + "b" * 32
        elif issue == "mismatched":
            next(c for c in verdict["checks"] if c["id"] == "evidence_refs")["evidence_refs"] = []
        else:
            if issue == "failed_and_stale":
                task["verification"].extend([verdict | {"status": "failed"},
                                             verdict | {"result_ref": "art_" + "b" * 32}])
            verdict["checks"] = [dict(c, id="analysis_time_evidence", evidence_refs=[], memory_refs=c["evidence_refs"])
                                 if c is query else dict(c, evidence_refs=[]) for c in verdict["checks"]]
        return task

    monkeypatch.setenv("DARA_EVAL_PRODUCT_FEATURES", "{}")
    monkeypatch.setattr(native_data, "record_task", record)
    binding = []
    model = native_data._control_model(binding, 1, "SELECT SUM(seats) AS answer FROM input_1")
    root = tmp_path / "runtime"
    root.mkdir()
    result = await native_data._project(root.resolve(), model, "How many seats?", [("seats.csv", b"seats\n2\n7\n")],
                                        binding, query_columns=("period", "answer"))
    assert "csv" not in result["query_component"]


@pytest.mark.asyncio
@pytest.mark.parametrize("issue", [None, "conversation", "message", "result", "type"])
async def test_extended_analysis_reads_only_published_conclusion(tmp_path, monkeypatch, issue):
    monkeypatch.setattr(extended_data, "_dab_answer", lambda *_: LONG_ANSWER)
    root = tmp_path / "runtime"
    root.mkdir()

    async def run():
        return await extended_data._project(root.resolve(), extended_data.Prompt("synthetic", "Which country leads?"),
                                            "payments.csv", b"issuing_country\nBE\n", "issuing")

    if issue:
        url = Dialogue.artifact_view_url

        def published(cid, mid, ref):
            return url("other" if issue == "conversation" else cid, "other" if issue == "message" else mid,
                       "other" if issue == "result" else ref)

        async def read(*_):
            assert issue == "type", "a mismatched view must not be requested"
            return LONG_ANSWER, "text/html"

        monkeypatch.setattr(Dialogue, "artifact_view_url", staticmethod(published))
        monkeypatch.setattr(Dialogue, "artifact_view", read)
        with pytest.raises(RuntimeError):
            await run()
        return
    result, _ = await run()
    assert result["verified"] and result["answer"] == LONG_ANSWER
    assert sum(route.endswith("/view") for route in result["routes"]) == 1
