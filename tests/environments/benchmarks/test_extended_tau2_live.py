import json
from pathlib import Path

import httpx
from openai import AsyncOpenAI
import pytest

from environments.benchmarks.harness_product import extended_tau2_live as live
from environments.benchmarks.harness_product.extended_tau2_live_native import _validate_assertions
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.config import ModelConfig
from harness.runtime.models.openai_responses import OpenAIResponsesAdapter


@pytest.mark.asyncio
async def test_dara_decider_preserves_native_schema_and_call_identity():
    def choose(context):
        assert [spec.name for spec in context.tool_specs] == ["lookup"]
        assert context.tool_specs[0].input_schema["properties"]["item"]["type"] == "string"
        assert context.messages[-1]["name"] == "lookup"
        assert context.messages[-1]["tool_call_id"] == "native-087"
        assert context.messages[-1]["is_error"]
        return tool_step(("lookup", {"item": "corrected"}))

    decider = live.dara_decider(ScriptedModelAdapter([choose, result_step("Found it.")]))
    view = {
        "role": "agent", "response_schema": None,
        "messages": [
            {"role": "user", "content": "Find the item."},
            {"role": "assistant", "content": "", "tool_calls": [
                {"name": "lookup", "arguments": {"item": "typo"}, "id": "native-087"},
            ]},
            {"role": "tool", "content": "No match", "id": "native-087", "error": True},
        ],
        "tools": [{"function": {"name": "lookup",
                               "parameters": {"type": "object", "properties": {"item": {"type": "string"}}}}}],
    }
    assert await decider(view) == {"calls": [{"name": "lookup", "arguments": {"item": "corrected"}}]}
    assert await decider(view) == {"text": "Found it."}


@pytest.mark.asyncio
async def test_native_tool_and_final_text_on_dara_responses_wire():
    received = []

    def reply(request):
        received.append(json.loads(request.content))
        if len(received) == 1:
            output = [{"id": "fc_1", "type": "function_call", "call_id": "call_1", "name": "lookup",
                       "arguments": '{"item":"notebook"}'}]
        else:
            output = [{"id": "msg_1", "type": "message", "status": "completed", "role": "assistant",
                       "content": [{"type": "output_text", "text": "It is available.", "annotations": []}]}]
        return httpx.Response(200, json={"id": "resp_1", "object": "response", "created_at": 0,
                                        "model": "gpt-6.2-sol", "status": "completed", "output": output,
                                        "parallel_tool_calls": True, "tool_choice": "auto", "tools": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as transport, AsyncOpenAI(
        base_url="https://fixture.invalid/v1", api_key="fake-test-key", http_client=transport, max_retries=0,
    ) as client:
        model = OpenAIResponsesAdapter(ModelConfig(provider="openai", model="gpt-6.2-sol",
                                                   reasoning_effort="low"), client=client)
        decide = live.dara_decider(model)
        view = {
            "role": "agent", "response_schema": None,
            "messages": [{"role": "system", "content": "Simulated store policy."},
                         {"role": "user", "content": "Look up a notebook."}],
            "tools": [{"function": {"name": "lookup", "parameters": {
                "type": "object", "properties": {"item": {"type": "string"}}, "required": ["item"],
            }}}],
        }
        step = await decide(view)
        assert step == {"calls": [{"name": "lookup", "arguments": {"item": "notebook"}}]}
        view["messages"].extend([
            {"role": "assistant", "content": "", "tool_calls": [{"id": "native-1", **step["calls"][0]}]},
            {"role": "tool", "id": "native-1", "content": "In stock"},
        ])
        assert await decide(view) == {"text": "It is available."}
    assert received[0]["reasoning"] == {"effort": "low"}
    assert received[0]["tools"][0]["name"] == "lookup"
    assert received[1]["input"][-1] == {
        "type": "function_call_output", "call_id": "native-1", "output": "In stock",
    }


def make_frame(root):
    data = root / "archive"
    manifests = data / "upstream-text" / "data" / "tau2"
    for dirname in ("benchmarks", "task_subsets"):
        (manifests / dirname).mkdir(parents=True)
    (manifests / "benchmarks/text.json").write_text(json.dumps({
        "cells": [{"domain": "retail", "language": "en"}],
        "task_subsets": {"retail": {"name": "retail_50"}},
    }), encoding="utf-8")
    (manifests / "task_subsets/retail_50.json").write_text(
        json.dumps({"task_ids": ["selected", "other"]}), encoding="utf-8")
    return data


@pytest.mark.asyncio
async def test_scoring_never_receives_participant_callbacks_or_drops_failed_trials(tmp_path, monkeypatch):
    data = make_frame(tmp_path)
    monkeypatch.setattr(live, "inspect_source", lambda _data: {"data_revision": "pinned"})
    monkeypatch.setattr(live, "_venv_python", lambda _out: Path("python"))
    phases = []

    async def phase(_binary, _upstream, name, trial, callbacks, _timeout):
        options = json.loads((trial / "settings.json").read_bytes())
        assert options["task_id"] == "selected"
        phases.append((options["trial"], name, set(callbacks)))
        if name == "simulate":
            if options["trial"] == 1:
                raise live.TrialFailed("fixture failed")
            return {"terminal_state": {"termination": "user_stop"}}, {"agent": 2, "user": 3}
        return {"native_reward": {"reward": 0.0}, "components": {"environment": {"reward": 1.0}},
                "pending_judge": []}, {"judge": 1}

    monkeypatch.setattr(live, "_phase", phase)
    result = await live.run_text(
        data, tmp_path / "results", domain="retail", task_id="selected", repeat=2,
        choose_agent=lambda _view: None, choose_user=lambda _view: None, choose_judge=lambda _view: None,
    )
    assert phases == [(0, "simulate", {"agent", "user"}), (0, "grade", {"judge"}),
                      (1, "simulate", {"agent", "user"})]
    assert result["trials_requested"] == 2
    assert result["trials_evaluated"] == 1
    assert result["trials_without_full_score"] == 1
    assert result["trials"][0]["native_reward"] == 0.0
    assert result["trials"][1]["error"]["detail"] == "fixture failed"
    assert result["official_dara_score"] is None
    with pytest.raises(ValueError, match="outside the frozen tau2 subset"):
        await live.run_text(data, tmp_path / "invalid", domain="retail", task_id="missing",
                            choose_agent=lambda _view: None, choose_user=lambda _view: None)
    assert not (tmp_path / "invalid").exists()


@pytest.mark.parametrize("verdicts", [
    [],
    [{"expectedOutcome": "observed", "reasoning": "bad type", "metExpectation": "false"}],
    [{"expectedOutcome": "an unrelated assertion", "reasoning": "wrong item", "metExpectation": True}],
])
def test_native_judge_rejects_incomplete_or_invalid_verdicts(verdicts):
    with pytest.raises(ValueError):
        _validate_assertions(json.dumps({"results": verdicts}), ["observed"])


def test_native_judge_preserves_a_negative_verdict():
    _validate_assertions(json.dumps({"results": [
        {"expectedOutcome": "observed", "reasoning": "not met", "metExpectation": False},
    ]}), ["observed"])


@pytest.mark.asyncio
async def test_official_channel_audit_is_separate_from_native_reward(tmp_path, monkeypatch):
    data = make_frame(tmp_path)
    monkeypatch.setattr(live, "inspect_source", lambda _: {})
    monkeypatch.setattr(live, "_check_release", lambda _: {})
    monkeypatch.setattr(live, "_venv_python", lambda _: Path("python"))
    calls = [{"id": "one"}, {"id": "two"}]
    messages = [
        {"role": "assistant", "content": "Hello"},
        {"role": "user", "content": "Do not count user tools", "tool_calls": calls},
        {"role": "assistant", "content": "  \n", "tool_calls": calls[:1]},
        {"role": "assistant", "content": "Looking up", "tool_calls": calls},
        {"role": "tool", "content": "Result"},
        {"role": "assistant", "content": None, "tool_calls": calls},
        {"role": "assistant", "content": "Updating", "tool_calls": calls[:1]},
    ]
    original = json.dumps(messages)

    async def phase(_binary, _upstream, name, trial, callbacks, _timeout):
        assert not json.loads((trial / "settings.json").read_bytes())["enforce_communication_protocol"]
        if name == "simulate":
            return {"terminal_state": {}, "simulation": {"messages": messages}}, {"agent": 4}
        assert not callbacks and json.dumps(messages) == original
        return {"native_reward": {"reward": 1.0}, "components": {"environment": {"reward": 1.0}},
                "pending_judge": []}, {}

    monkeypatch.setattr(live, "_phase", phase)
    out = tmp_path / "results"
    result = await live.run_text(data, out, domain="retail", task_id="selected", official=True,
                                 seed=300, max_steps=200, choose_agent=lambda _: None, choose_user=lambda _: None)
    row, = result["trials"]
    assert row["assistant_channel"] == {"text_with_tools": [3, 6], "multiple_tool_calls": [3, 5]}
    assert row["native_reward"] == 1.0 and row["status"] == "evaluated"
    assert row == json.loads((out / "trial-000/receipt.json").read_bytes())
