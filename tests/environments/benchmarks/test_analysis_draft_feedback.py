"""Scripted authors exercise the real product, receipts and final verification."""
import json
import re

import pytest
from openai.types.chat import ChatCompletion

from harness.contracts import Limits, Usage
from harness.runtime.models import ModelConfig, OpenAIChatAdapter, ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ToolNames
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("issue,action", [
    ("ambiguous_cell", "repair"),
    ("misplaced_reference", "repair"),
    ("answer_section", "repair"),
    ("nested_amount", "repair"),
    ("nested_amount", "ignore"),
    ("period_mismatch", "repair"),
    ("period_mismatch", "ignore"),
    ("no_same_period_cell", "repair"),
    ("no_same_period_cell", "csv"),
    ("ambiguous_cell", "last_batch"),
    ("ambiguous_cell", "submit_old"),
    ("no_same_period_cell", "ignore"),
    ("misplaced_reference", "no_slot"),
])
async def test_check_saved_answer_before_submit(tmp_path, issue, action):
    # Five calls fit a rewrite before submission but not an extra submit/repair cycle.
    binding, ids = [], []
    limits = Limits(max_model_calls=5, max_tool_calls=3 if action == "no_slot" else 4,
                    max_total_tokens=90_000)
    csv = action == "csv"
    sql = "SELECT units FROM sales ORDER BY period" if csv else "SELECT period, units FROM sales ORDER BY period"

    def write(ctx, *, correcting=False):
        ref, = QUERY_REF.findall(tool_text(ctx))
        citation = json.dumps(dict(query_ref=ref, column="units", row=0, period="2026-01-01", label="units"))
        marker = f"<!-- da-ref: {citation} -->"
        good = "2026-01-01: 82376" + marker
        bad = {"ambiguous_cell": "82376", "misplaced_reference": "**82376**" + marker,
               "period_mismatch": "2026-01-02: 82376" + marker + "\nUnverified: 98637\n" + good +
                                  "\n**82376**" + marker,
               "answer_section": "### Overview\n", "nested_amount": "Findings\n### Detail\n82376",
               "no_same_period_cell": "2026-02-01: 82376"}
        answer = ("The requested rows are in the table." if csv else good) if correcting else bad[issue]
        body = f"## Question\nFirst count?\n## Answer\n{answer}\n## Evidence\n{ref}"
        write_call = ("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": body})
        if action == "last_batch":
            return tool_step(write_call, ("data.query", {"sql": sql}))
        return tool_step(write_call)

    def check(ctx):
        feedback = [m for m in ctx.messages if m.get("kind") == "analysis_draft_feedback"]
        if action in ("no_slot", "last_batch"):
            assert not feedback
        else:
            entry, = feedback
            message = entry["content"].split("Draft check, Answer: ", 1)[1]
            assert entry["role"] == "tool" and not entry.get("is_error")
            if issue == "answer_section":
                assert issue in message and "## Answer" in message
            elif issue == "nested_amount":
                assert "ambiguous_cell" in message and "line 3, column" in message
            elif issue == "period_mismatch":
                assert "period_mismatch" in message and "one period per line" in message
                assert "line 2" in message and "line 4" in message and "line 3" not in message
                assert "Next call artifacts.write" in message
            else:
                assert issue in message and "line 1, column" in message
            if csv:
                assert "CSV columns unchanged" in message and "add a period" not in message
                assert "corrected full analysis" not in message
            elif issue not in {"answer_section", "period_mismatch"}:
                assert "Next call artifacts.write" in message and "entire Answer" in message
                assert "after its number or unit" in message
            assert all(x not in message for x in ("82376", "98637", "2026-01", "PRIVATE_LABEL"))
        if action in ("ignore", "no_slot", "last_batch"):
            return submit(ctx)
        assert "artifacts.write" in [tool.name for tool in ctx.tool_specs]
        return write(ctx, correcting=True)

    def submit(ctx):
        ids.extend(re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx)))
        return result_step("Report ready.", {"analysis": ids[0 if action == "submit_old" else -1]},
                           QUERY_REF.findall(tool_text(ctx)))

    script = [lambda _: tool_step(("data.connect", {"path": binding[0]["path"], "name": "sales"})),
              tool_step(("data.query", {"sql": sql})), write, check]
    if action not in ("ignore", "no_slot", "last_batch"):
        script.append(submit)
    model = RecordingModel(ScriptedModelAdapter(script), limits.max_model_calls, ("PRIVATE_LABEL",))
    (tmp_path / "runtime").mkdir()
    goal = ('Return the rows as a CSV.\nCSV output schema: {"columns":["units"]}' if csv
            else "Report the first daily count.")
    record = await _project((tmp_path / "runtime").resolve(), model, goal,
                            [("sales.csv", b"period,units\n2026-01-01,82376\n2026-01-02,98637\n")],
                            binding, limits=limits)
    task = record["task"]
    assert task["effective_capability"] == "data_analysis@4"
    assert task["usage"]["model_calls"] == len(script), task["error"]
    assert task["usage"]["tool_calls"] == len(script) - 1 + int(action == "last_batch")
    assert len(set(ids)) == len(script) - 3
    assert not any(c["blocked_fixture_label"] or c["analysis_preflight"] for c in model.calls)
    assert len(task["verification"]) == 1
    if csv:
        assert record["verified"] and "table" in record["answer"]
    elif action == "repair":
        assert record["verified"] and "82376" in record["answer"] and "da-ref" not in record["answer"]
    else:
        assert not record["verified"] and not record["answer"]
        assert task["error"]["code"] == "verification_failed"
        assert any(c["id"] == "report_numbers" and c["status"] == "failed"
                   for c in task["verification"][0]["checks"])


@pytest.mark.asyncio
async def test_low_budget_draft_keeps_recent_query_and_allows_standalone_submission(tmp_path):
    # Synthetic long transcript. Only the remaining token balance comes from the old 074 run.
    binding, cited = [], []
    limits = Limits(max_model_calls=20, max_tool_calls=24, max_total_tokens=240_000, timeout_sec=600)
    sql = "SELECT period, units FROM sales ORDER BY period"

    def prepare(i):
        def step(ctx):
            call = (("data.connect", {"path": binding[0]["path"], "name": "sales"}) if i == 0 else
                    ("data.query", {"sql": sql}))
            usage = Usage(model_calls=1, input_tokens=7393 + 4000 * i + (4 if i == 7 else 0), output_tokens=4000)
            return tool_step(call, text="old " * 2900).model_copy(update={"usage": usage})
        return step

    def write(ctx):
        assert ctx.remaining_budget.total_tokens == 36_852
        assert any(m.get("kind") == "analysis_draft_compression" for m in ctx.messages)
        assert "Report daily units" in ctx.model_dump_json() and "82376" in tool_text(ctx)
        ref = QUERY_REF.findall(tool_text(ctx))[-1]
        cited.append(ref)
        marker = json.dumps(dict(query_ref=ref, column="units", row=0, period="day", label="units"))
        body = f"## Question\nDaily units?\n## Answer\n82376<!-- da-ref: {marker} -->\n## Evidence\n{ref}"
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": body}))

    def submit(ctx):
        inventory, = [m for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        artifact, refs = inventory["content"].split("Artifact IDs: ", 1)[1].split(". Current query receipt IDs: ", 1)
        assert cited and json.loads(refs)[-1] == cited[0]
        return result_step("Report ready.", json.loads(artifact), cited)

    adapter = ScriptedModelAdapter([*(prepare(i) for i in range(8)), write, submit], max_output_tokens=4096)
    model = RecordingModel(adapter, limits.max_model_calls, ("PRIVATE_LABEL",))
    (tmp_path / "runtime").mkdir()
    record = await _project((tmp_path / "runtime").resolve(), model, "Report daily units.",
                            [("sales.csv", b"period,units\nday,82376\n")], binding, limits=limits)
    assert record["verified"], record["task"]["error"]
    assert adapter.max_tokens_seen[8] == 4096 and adapter.max_tokens_seen[9] >= 1024
    assert adapter.calls[7].tool_specs == adapter.calls[8].tool_specs
    assert model.calls[8]["draft_compressed"] and not model.calls[7]["draft_compressed"]
    assert model.calls[9]["tools"] == ["submit_result"]
    assert record["task"]["usage"]["total_tokens"] <= limits.max_total_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("long_draft", [False, True])
async def test_truncated_batch_reuses_successful_receipt_without_repeating_sql(tmp_path, long_draft):
    binding, cited = [], []
    limits = Limits(max_model_calls=4, max_tool_calls=4, max_total_tokens=80_000)
    adapter = OpenAIChatAdapter(ModelConfig(provider="custom", model="offline", base_url="http://localhost/v1"),
                                client=object())

    def query(ctx):
        names = ToolNames(ctx.tool_specs)
        sql = "SELECT 'all' AS period, sum(units) AS units FROM sales"
        calls = [{"id": key, "type": "function", "function": {"name": names.to_wire("data.query"), "arguments": raw}}
                 for key, raw in [("q1", json.dumps({"sql": sql})), ("q2", '{"sql":')]]
        response = ChatCompletion.model_validate({
            "id": "synthetic", "object": "chat.completion", "model": "offline", "created": 0,
            "choices": [{"index": 0, "message": {"role": "assistant", "tool_calls": calls},
                         "finish_reason": "length"}],
            "usage": {"prompt_tokens": 6000, "completion_tokens": 4096, "total_tokens": 10096}})
        return adapter.parse_response(response, names=names)

    def write(ctx):
        assert "Do not repeat the batch" in ctx.model_dump_json()
        assert [m["tool_call_id"] for m in ctx.messages if m.get("tool_call_id") in {"q1", "q2"}] == ["q1", "q2"]
        ref, = QUERY_REF.findall(tool_text(ctx))
        cited.append(ref)
        marker = json.dumps(dict(query_ref=ref, column="units", row=0, period="all", label="total"))
        body = f"## Question\nTotal?\n## Answer\n8<!-- da-ref: {marker} -->\n## Evidence\n{ref}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        artifact, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": artifact}, cited)

    script = [lambda _: tool_step(("data.connect", {"path": binding[0]["path"], "name": "sales"})),
              query, write, submit]
    scripted = ScriptedModelAdapter(script, max_output_tokens=8192 if long_draft else 4096)
    model = RecordingModel(scripted, 4, ("PRIVATE_LABEL",))
    if long_draft:
        model.reserve_long_drafts()
    (tmp_path / "runtime").mkdir()
    result = await _project((tmp_path / "runtime").resolve(), model, "Total units?",
                            [("sales.csv", b"units\n3\n5\n")], binding, limits=limits)
    assert result["verified"] and result["answer"] == "8", result["task"]["error"]
    assert scripted.max_tokens_seen == [4096, 4096, 8192 if long_draft else 4096, 4096]
    assert result["task"]["usage"]["tool_calls"] == 3
    assert [s["tool"] for s in result["tool_results"]] == ["data.connect", "data.query", "artifacts.write"]
