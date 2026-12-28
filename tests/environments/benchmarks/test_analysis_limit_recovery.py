"""Exercise paid, actionless model errors with a scripted adapter and the isolated worker."""
import json
import re

import pytest
from openai.types.chat import ChatCompletion

from harness.contracts import Limits, Usage
from harness.runtime.models import ModelConfig, OpenAIChatAdapter, ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ModelError, ToolNames
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


def _parse_limit(ctx, tokens, *, malformed):
    parser = OpenAIChatAdapter(ModelConfig(provider="custom", model="offline", base_url="http://localhost/v1"),
                               client=object())
    names = ToolNames(ctx.tool_specs)
    message = {"role": "assistant", "content": "", "reasoning_content": "PRIVATE-FAILED-REASONING"}
    if malformed:
        message["tool_calls"] = [
            {"id": f"PRIVATE-FAILED-CALL-{i}", "type": "function",
             "function": {"name": names.to_wire("data.query"), "arguments": '{"sql":"PRIVATE-FAILED-SQL'}}
            for i in range(2)
        ]
    response = ChatCompletion.model_validate({
        "id": "synthetic", "object": "chat.completion", "model": "offline", "created": 0,
        "choices": [{"index": 0, "message": message, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 13_897, "completion_tokens": tokens, "total_tokens": 13_897 + tokens,
                  "completion_tokens_details": {"reasoning_tokens": tokens - 64 if malformed else tokens}},
    })
    return parser.parse_response(response, names=names)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario, retry_caps", [
    ("full", [8192]),
    ("malformed_batch", [8192]),
    ("short", [4096]),
    ("full_then_short", [8192, 4096]),
    ("no_extension", [4096]),
    ("no_query_yet", [4096]),
    ("exhaust_retries", [8192, 8192]),
])
async def test_actionless_limit_recovery_before_delivery(tmp_path, scenario, retry_caps):
    limits = Limits(max_model_calls=20, max_tool_calls=24, max_total_tokens=240_000, timeout_sec=600)
    bound, charges = [], []

    def fail(ctx):
        # Consume the granted window, as in the agriculture run. No usable action was returned.
        short = scenario == "short" or (scenario == "full_then_short" and len(charges) == 1)
        tokens = 17 if short else adapter.max_tokens_seen[-1]
        charges.append(tokens)
        if not short:
            return _parse_limit(ctx, tokens, malformed=scenario == "malformed_batch")
        usage = Usage(model_calls=1, input_tokens=13_897, output_tokens=tokens)
        raise ModelError("PRIVATE-FAILED-OUTPUT", retryable=True, usage=usage)

    def write(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        marker = json.dumps(dict(query_ref=ref, column="units", row=0, period="all", label="units"))
        text = f"## Question\nTotal units?\n## Answer\n8<!-- da-ref: {marker} -->\n## Evidence\n{ref}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def submit(ctx):
        artifact, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": artifact}, QUERY_REF.findall(tool_text(ctx)))

    def profile(_):
        return tool_step(("data.profile", {"path": bound[0]["path"]}))

    query = tool_step(("data.query", {"sql": "SELECT 'all' AS period, sum(units) AS units FROM sales"}))
    early = scenario == "no_query_yet"
    stop = scenario == "exhaust_retries"
    failures = {"full_then_short": 2, "exhaust_retries": 3}.get(scenario, 1)
    script = [lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "sales"})),
              profile if early else query,
              *([fail] * failures),
              query if early else profile, write, submit]
    extended = scenario != "no_extension"
    adapter = ScriptedModelAdapter(script, max_output_tokens=8192 if extended else 4096)
    model = RecordingModel(adapter, limits.max_model_calls, ("PRIVATE-FAILED-",))
    if extended:
        model.reserve_long_drafts()
    root = tmp_path / "runtime"
    root.mkdir()
    result = await _project(root.resolve(), model, "Total units?", [("sales.csv", b"units\n3\n5\n")],
                            bound, limits=limits)
    task = result["task"]
    assert task["requested_capability"] == "data_analysis@5" and task["effective_capability"] == "data_analysis@4"
    expected = [4096, 4096, 4096, *retry_caps]
    if not stop:
        expected.extend([4096, 4096])  # Subsequent writing and submission use the ordinary window.
    assert adapter.max_tokens_seen == expected
    assert all(ctx.tool_specs == adapter.calls[2].tool_specs for ctx in adapter.calls[3:3 + len(retry_caps)])
    assert not any(call["blocked_fixture_label"] for call in model.calls)
    assert task["usage"]["model_calls"] == (5 if stop else 5 + failures)
    assert task["usage"]["output_tokens"] == sum(charges) + (2 if stop else 5) * 20
    assert [step["tool"] for step in result["tool_results"]].count("data.query") == 1
    assert all(step["status"] == "succeeded" for step in result["tool_results"])
    if stop:
        assert not result["verified"] and task["error"]["code"] == "model_error"
        assert task["usage"]["tool_calls"] == 2
    else:
        assert result["verified"] and result["answer"] == "8"
        assert task["usage"]["tool_calls"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("failures, outside", [(0, False), (1, False), (2, False), (2, True)])
async def test_full_rewrite_after_actionless_limit(tmp_path, failures, outside):
    paths, refs = [], []

    def write(body):
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        table, = re.findall(r"\{\{table:q[a-f0-9]{12}\}\}", tool_text(ctx))
        if outside:
            return write("## Question\nHow busy are the depots?\n## Answer\n" + table +
                         "\n## Evidence\n" + refs[0] + " {{cell:" + refs[0] + ":0:9}}")
        return write("## Question\nHow busy are the depots?\n## Answer\n" + table +
                     "\nPeak: {{cell:" + refs[0] + ":0:9}}\nUnverified claims\nCapacity: 43\nPeak: 85\n"
                     "Coverage: 5\nAverage: 74\n## Evidence\n" + refs[0])

    wire = OpenAIChatAdapter(ModelConfig(provider="deepseek", model="offline", max_output_tokens=8192,
                                         base_url="http://localhost/v1"), client=object())
    requests = []

    def repair(ctx):
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        source, = packet["queries"]
        assert source["table"] in packet["complete_draft"] and source["cell_cost"] == 6
        assert packet["complete_draft"].count("{{cell:") == 1
        failed, = packet["bad_cells"]
        assert failed["code"] == "cell_coordinates" and failed["index"] == 7
        limit = model.calls[-1]["max_output_tokens"]
        assert limit == 8192
        body = wire.build_request(ctx, max_output_tokens=limit)
        assert body not in requests
        if len(requests) == 2:
            assert body["messages"][:-1] == requests[1]["messages"][:-2]
            assert body["tools"] == requests[0]["tools"] == requests[1]["tools"]
            assert len(body["messages"][-1]["content"]) < len(requests[1]["messages"][-2]["content"])
            assert "## Answer" in body["messages"][-1]["content"] and "table" in body["messages"][-1]["content"]
        requests.append(body)
        if len(requests) <= failures:
            return _parse_limit(ctx, limit, malformed=False)
        return write("## Answer\n" + source["table"] +
                     "\n\nOutbound shipments are highest at East. Operating capacity is unknown.")

    def submit(ctx):
        notes = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if notes:
            ids = json.JSONDecoder().raw_decode(notes[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            ids = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))[-1]}
        return result_step("Report ready.", ids, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "depots"})),
             tool_step(("data.query", {"sql": "SELECT depot AS period, inbound, outbound FROM depots ORDER BY depot"})),
             draft, *([repair] * (failures + 1)), submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 7, ("PRIVATE-FAILED-",),
                           focus_report_edits=True)
    model.reserve_long_drafts()
    root = tmp_path / "worker"
    root.mkdir()
    data = b"depot,inbound,outbound\nWest,2,4\nNorth,3,2\nEast,1,6\n"
    result = await _project(root.resolve(), model, "Review shipments by depot.",
                            [("depot.csv", data)], paths,
                            limits=Limits(max_model_calls=7, max_tool_calls=8, max_total_tokens=150_000))
    if outside:
        task = result["task"]
        assert not result["verified"] and task["error"]["code"] == "model_error"
        assert len(model.calls) == task["usage"]["model_calls"] == 5
        assert task["usage"]["output_tokens"] == 3 * 20 + 2 * 8192
        return
    assert result["verified"] and "| East | 1 | 6 |" in result["answer"]
    assert "Capacity: 43" not in result["answer"] and "unknown" in result["answer"]
    assert len(model.calls) == 5 + failures and model.calls[3 + failures]["analysis_writes"][0]["cells_bound"] == 6
