from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import extended_tau2_live, interactive_generate, personal_live
from environments.benchmarks.harness_product.interactive_worker import native_worker
from environments.benchmarks.harness_product.personal_live_native import _changed_app_states
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Usage
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ModelError


@pytest.mark.asyncio
async def test_tau2_retry_is_a_metered_worker_call_and_publishes_only_verified_decision():
    seen = []

    def transient(ctx):
        seen.append(ctx)
        raise ModelError("simulated no response", retryable=True, responded=False)

    def action(ctx):
        seen.append(ctx)
        return tool_step(("store_lookup", {"sku": "A1"})).model_copy(update={
            "usage": Usage(model_calls=1, input_tokens=20, output_tokens=7)})

    model = RecordingModel(ScriptedModelAdapter([transient, action]), 2, ())
    records, routes = [], []
    view = {"role": "agent", "response_schema": None, "tools": [{"function": {
        "name": "store_lookup", "parameters": {"type": "object", "properties": {"sku": {"type": "string"}}}}}],
            "messages": [{"role": "system", "content": "Public store policy"},
                         {"role": "user", "content": "Find the sample notebook."}]}

    def guard(_):
        if len(model.calls) >= 2:
            raise ModelError("over combined cap")

    async with native_worker("fixture-model", guard, records, routes) as deliver:
        response = await deliver("agent", view, extended_tau2_live.dara_decider(model))
    assert response == {"calls": [{"name": "store_lookup", "arguments": {"sku": "A1"}}]}
    first, second = seen
    assert first.task_id == second.task_id and first.task_id.startswith("task_")
    assert first.messages == second.messages and [spec.name for spec in first.tool_specs] == ["store_lookup"]
    assert any(row["role"] == "system" and "isolated simulated environment" in row["content"] for row in first.messages)
    boundary = next(m["content"] for m in first.messages if "isolated simulated environment" in m["content"])
    assert "Worker handles the outer submit_result" in boundary and "Only simulator feedback" in boundary
    assert "complete user-facing reply" in first.messages[0]["content"]
    visible = [(r["role"], r["content"]) for r in first.messages]
    assert visible.index(("system", "Public store policy")) < visible.index(("user", "Find the sample notebook."))
    receipt, = records
    assert receipt["verified"] and receipt["adapter_attempts"] == len(model.calls) == 2
    assert receipt["model_errors"] == [{"retryable": True, "will_retry": True, "http_status": None,
                                        "responded": False, "quota_exhausted": False}]
    assert any(check["id"] == "artifact_readable" and check["status"] == "passed"
               for verdict in receipt["verification"] for check in verdict["checks"])
    assert "POST /conversations/{cid}/messages" in routes


@pytest.mark.asyncio
@pytest.mark.parametrize("retryable", [False, True])
async def test_terminal_or_budget_blocked_error_never_yields_native_action(retryable):
    def rejected(_):
        raise ModelError("fixture failure", retryable=retryable, status_code=503 if retryable else 400, responded=True)

    model = RecordingModel(ScriptedModelAdapter([rejected]), 2, ())
    records = []

    def cap(_):
        if len(model.calls):
            raise ModelError("combined budget exhausted")

    async with native_worker("fixture-model", cap, records, []) as deliver:
        with pytest.raises(RuntimeError, match="did not verify"):
            await deliver("agent", {"role": "agent", "messages": [{"role": "user", "content": "Fixture"}]},
                          personal_live.dara_text(model))
    assert len(model.calls) == 1
    assert records[0]["verified"] is False
    assert records[0]["model_errors"][0]["http_status"] == (503 if retryable else 400)


@pytest.mark.asyncio
async def test_pare_preserves_native_user_and_allows_read_then_write_after_acceptance(tmp_path, monkeypatch):
    user_contexts = []

    def user(ctx):
        assert ctx.task_id == "proactive-user"
        assert ctx.messages == [{"role": "system", "content": "Native persona"},
                                {"role": "system", "content": interactive_generate.PARE_FORMAT},
                                {"role": "user", "content": "Request confirmation."}]
        user_contexts.append(ctx.messages)
        if len(user_contexts) == 1:
            raise ModelError("simulated role transport timeout", retryable=True, responded=False)
        return result_step('Action: {"action":"accept","action_input":{}}')

    def inspect(ctx):
        assert ctx.task_id.startswith("task_") and "Accepted" in ctx.messages[-1]["content"]
        return result_step('Action: {"action":"read","action_input":{}}')

    def write(ctx):
        assert ctx.task_id.startswith("task_") and "Current revision" in ctx.messages[-1]["content"]
        return result_step('Action: {"action":"write","action_input":{"revision":1}}')

    models = iter([RecordingModel(ScriptedModelAdapter([]), 4, ()),
                   RecordingModel(ScriptedModelAdapter([user, user]), 4, ()),
                   RecordingModel(ScriptedModelAdapter([inspect, write]), 4, ())])

    @asynccontextmanager
    async def offline(_limit):
        yield next(models)

    async def run_native(dataset, input_root, trial, *, callbacks, pare_execute_iterations, max_calls, **kwargs):
        assert dataset == "pare" and pare_execute_iterations == 4 and max_calls == 4
        trial.mkdir()
        def view(role, message):
            return {"role": role, "messages": [{"role": "user", "content": message}]}

        user_view = view("user", "Request confirmation.")
        user_view["messages"].insert(0, {"role": "system", "content": "Native persona"})
        approval = await callbacks["user"](user_view)
        assert json.loads(approval.removeprefix("Action: "))["action"] == "accept"
        first = await callbacks["execute"](view("execute", "Accepted"))
        assert json.loads(first.removeprefix("Action: "))["action"] == "read"
        second = await callbacks["execute"](view("execute", "Current revision is 1."))
        assert json.loads(second.removeprefix("Action: ")) == {"action": "write", "action_input": {"revision": 1}}
        return {"trials_failed": 0}

    monkeypatch.setattr(interactive_generate, "formal_model", offline)
    monkeypatch.setattr(interactive_generate, "formal_config", lambda: SimpleNamespace(
        model="fixture-model", reasoning_effort="low", api_key_env="fixture", api_key=lambda: None))
    monkeypatch.setattr(personal_live, "run_live", run_native)
    out = tmp_path / "trial"
    args = SimpleNamespace(dataset="pare", case="generic", root=tmp_path, out=out, max_calls=4,
                           max_steps=10, native_python=None, repeat=1)
    assert await interactive_generate.execute(args)
    audit = json.loads((out / "audit.json").read_bytes())
    assert audit["product_worker"] and audit["native_path"] == "native/run.json"
    assert [row["role"] for row in audit["worker_turns"]] == ["execute", "execute"]
    assert all(len(row["model_measurements"]) == 1 for row in audit["worker_turns"])
    assert [m["role"] for m in audit["native_measurements"]] == ["user", "user"]
    assert all(m["native_usage"] is None for m in audit["native_measurements"])
    assert user_contexts[0] == user_contexts[1]
    assert audit["native_retries"] == [{"role": "user", "http_status": None, "responded": False}]
    assert {role: len(calls) for role, calls in audit["calls"].items()} == {"observe": 0, "user": 2, "execute": 2}


def test_native_state_delta_is_separate_from_pare_write_counter():
    initial = [{"name": "Notes", "app_state": {"folders": ["Inbox"]}},
               {"name": "Other", "app_state": {"entries": []}}]
    terminal = {"Notes": {"folders": ["Inbox", "Created"]}, "Other": {"entries": []}}
    assert _changed_app_states(initial, terminal) == ["Notes"]
