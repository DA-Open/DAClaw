"""Exercise the isolated v5 request with the actual memory-free v4 policy. No provider calls."""
import json
import re
from types import SimpleNamespace

import pytest

from harness.contracts import Limits, RemainingBudget, ToolSpec, Usage
from harness.runtime import messages as msg
from harness.runtime.budget import analysis_delivery_stage
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.runner import AgentRunner

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", ["valid", "invalid", "last_work_round"])
async def test_isolated_project_reserves_last_tool_then_rechecks_summary(tmp_path, retry):
    binding = []
    last_round = retry == "last_work_round"
    limits = Limits(max_model_calls=4 if last_round else 6, max_tool_calls=12 if last_round else 3,
                    max_total_tokens=82_000)
    sql = "SELECT 'all' AS period, sum(units) AS answer FROM sales"
    seen = {}

    def write(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        seen["ref"] = ref
        citation = json.dumps({"query_ref": ref, "column": "answer", "row": 0, "period": "all", "label": "units"})
        body = f"## Question\nTotal units?\n## Answer\n8<!-- da-ref: {citation} -->\n## Evidence\n{ref}"
        # An optional call in the same batch must not consume the last slot.
        return tool_step(("data.query", {"sql": sql}), ("artifacts.write", {
            "name": "analysis", "media_type": "text/markdown", "content": body}))

    def submit(ctx, repair=False):
        submission, = [spec for spec in ctx.tool_specs if spec.name == "submit_result"]
        status = submission.input_schema["properties"]["summary"]["description"]
        assert "status" in status.lower() and "without numbers" in status.lower()
        assert status != msg.DIALOGUE_SUBMIT_RESULT_SPEC.input_schema["properties"]["summary"]["description"]
        artifact, = re.findall(r"wrote artifact.+? as (art_[a-zA-Z0-9]+)", tool_text(ctx))
        summary = "Analysis ready." if last_round or (repair and retry == "valid") else "The answer is 93426 units."
        return result_step(summary, {"analysis": artifact}, [seen["ref"]])

    script = [lambda _: tool_step(("data.connect", {"path": binding[0]["path"], "name": "sales"})),
              tool_step(("data.query", {"sql": sql})), write, submit, lambda ctx: submit(ctx, repair=True)]
    adapter = ScriptedModelAdapter(script, max_output_tokens=4096)
    model = RecordingModel(adapter, limits.max_model_calls, ("PRIVATE_LABEL",))
    (tmp_path / "runtime").mkdir()
    record = await _project((tmp_path / "runtime").resolve(), model, "Total units?",
                            [("sales.csv", b"units\n3\n5\n")], binding, limits=limits)
    task = record["task"]
    assert (task["requested_capability"], task["effective_capability"]) == ("data_analysis@5", "data_analysis@4")
    assert task["usage"]["model_calls"] == (4 if last_round else 5), task["error"]
    assert task["usage"]["tool_calls"] == 3
    assert not any(t.startswith("memory.") for c in model.calls for t in c["tools"])
    assert model.calls[2]["tools"] == model.calls[1]["tools"]
    assert {"data.query", "artifacts.write", "submit_result"} <= set(model.calls[2]["tools"])
    assert [r["tool"] for r in record["tool_results"]] == ["data.connect", "data.query", "artifacts.write"]
    assert "One tool slot is reserved" in tool_text(adapter.calls[3])
    if last_round:
        assert model.calls[2]["remaining"]["tool_calls"] > 1
        assert record["verified"] and record["answer"] == "8"
        return
    assert any("Only the status summary failed" in m.get("content", "") for m in adapter.calls[4].messages)
    assert model.calls[-1]["tools"] == ["submit_result"] and model.calls[-1]["analysis_preflight"]
    assert model.calls[-1]["remaining"]["tool_calls"] == 0
    assert task["budget_reminders"][-1]["tier"] == "wrap_up"
    assert record["verified"] == (retry == "valid")
    if retry == "valid":
        assert record["answer"] == "8"
    else:
        assert task["error"]["code"] == "verification_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["receipt", "cited_amount", "uncited", "wrong_amount"])
async def test_final_receipt_preserves_the_authors_summary_and_all_checks(tmp_path, mode):
    binding, seen = [], {}
    sql = "SELECT region AS period, units FROM inventory ORDER BY region"

    def write(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        seen["ref"] = ref
        mark = dict(query_ref=ref, column="units", row=0, period="East", label="units")
        seen["citation"] = "<!-- da-ref: " + json.dumps(mark) + " -->"
        body = "## Question\nEast inventory?\n## Answer\n8" + seen["citation"] + "\n## Evidence\n" + ref
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": body}))

    def submit(ctx):
        text = tool_text(ctx)
        saved, = re.findall(r"wrote artifact 'analysis' as (art_\w+)", text)
        assert [tool.name for tool in ctx.tool_specs] == ["submit_result"]
        found = re.search(r'\{"artifacts":\{"analysis":"art_[a-f0-9]+"\},"evidence":\[.*?\],"summary":"[^"]+"\}', text)
        if mode == "receipt":
            assert found
            args = json.loads(found.group())
            assert args["artifacts"] == {"analysis": saved} and args["evidence"] == [seen["ref"]]
            assert not any(c.isdigit() for c in args["summary"])
            return result_step(args["summary"], args["artifacts"], args["evidence"])
        value = "9" if mode == "wrong_amount" else "8"
        summary = value + ("" if mode == "uncited" else seen["citation"])
        return result_step(summary, {"analysis": saved}, [seen["ref"]])

    script = [lambda _: tool_step(("data.connect", {"path": binding[0]["path"], "name": "inventory"})),
              tool_step(("data.query", {"sql": sql})), write, submit]
    model = RecordingModel(ScriptedModelAdapter(script, max_output_tokens=4096), 4, (), focus_report_edits=True)
    path = tmp_path / "product"
    path.mkdir()
    limits = Limits(max_model_calls=4, max_tool_calls=7, max_total_tokens=85_000)
    env = await _project(path, model, "East inventory?", [("inventory.csv", b"region,units\nEast,8\nWest,3\n")],
                         binding, limits=limits)
    assert len(model.calls) == 4 and env["task"]["usage"]["tool_calls"] == 3
    assert env["verified"] == (mode in ("receipt", "cited_amount"))
    if env["verified"]:
        assert env["answer"] == "8"
    else:
        assert not env["answer"]
        check, = [c for c in env["task"]["verification"][-1]["checks"] if c["status"] == "failed"]
        assert check["id"] == "report_numbers" and check["location"] == "summary"


def test_explicit_v4_and_memory_reads_do_not_start_new_close_policy():
    limits = Limits(max_tool_calls=3)
    remaining = RemainingBudget.compute(limits, Usage(tool_calls=2), 0)
    runner = SimpleNamespace(_reminders=SimpleNamespace(
        config=SimpleNamespace(reserve_model_calls=1), text=lambda *_: "Wrap up"))
    for requested, history in (("data_analysis@4", []), ("data_analysis@5", [msg.tool_result(
            "m", "memory.read", "no receipt", is_error=True)])):
        writer = ToolSpec(name="artifacts.write", description="analysis", read_only=False, side_effects=True)
        run = SimpleNamespace(context=SimpleNamespace(checkpoint=None), model=SimpleNamespace(), tools=[writer],
                              messages=[msg.tool_result("q", "data.query", "query_ref: art_" + "a" * 32), *history],
                              delivery_stage=None, reserve_analysis_write=False)
        task = SimpleNamespace(limits=limits, capability_ref=requested)
        AgentRunner._analysis_budget(runner, task, run, remaining, msg.CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC)
        assert not run.reserve_analysis_write and run.delivery_stage is None


@pytest.mark.parametrize(("seconds", "stage"), [(16, None), (107, "finish_checks"), (156, "write")])
def test_elapsed_work_predicts_deadline_pressure(seconds, stage):
    limits = Limits(max_model_calls=12, max_total_tokens=96_000, max_tool_calls=24, timeout_sec=210)
    remaining = RemainingBudget.compute(limits, Usage(model_calls=3, tool_calls=12), seconds)
    assert analysis_delivery_stage(remaining, limits, work_cost=12000, submit_cost=11500, required_tools=1) == stage


@pytest.mark.asyncio
@pytest.mark.parametrize("dataset", ["dsbench", "dataagentbench", "dataclawbench"])
async def test_preserve_user_question_on_the_generic_project_route(dataset, tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from environments.benchmarks.harness_product import native_data

    prompt = "Which option?\nDescribe your choice.  \r\n"
    args = SimpleNamespace(command="solve", output=tmp_path, dataset=dataset, model_url=None,
                           model="scripted", formal_gpt=False)

    @asynccontextmanager
    async def scripted(*args, **kwargs):
        yield object()

    async def capture(runtime, model, question, files, binding):
        assert question == prompt
        return {"sent": question}

    monkeypatch.setattr(native_data, "model_for", scripted)
    monkeypatch.setattr(native_data, "_project", capture)
    result = await native_data._execute(args, tmp_path, SimpleNamespace(prompt=prompt), [])
    assert result["sent"] == json.loads((tmp_path / "solver-request.json").read_bytes())["question"] == prompt
