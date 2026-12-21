"""Provider completion flags must gate an entire Responses batch before the gateway."""
import json
from types import SimpleNamespace

import pytest
from openai.types.responses import Response

from harness.agents import AgentRegistry
from harness.config import HarnessConfig
from harness.context.builder import SimpleContextBuilder, StaticInstructions, StaticToolCatalog
from harness.contracts import (
    AgentRole, ErrorCode, EventType, RunLane, StepKind, TaskOrigin, TaskRequest, TaskStatus, TriggerType, Usage,
)
from harness.runtime.models import ModelConfig, ModelError, OpenAIResponsesAdapter
from harness.tasks.service import TaskService
from harness.tasks.worker import Worker

from ..fakes import ACTOR, READ, WRITE, NoMemory, NoRecompute
from .test_runner import Harness


def call(name="artifacts_write", arguments='{"name":"draft","content":"synthetic-marker"}', status="completed"):
    item = {"type": "function_call", "call_id": "call_" + name, "name": name, "arguments": arguments}
    if status is not None:
        item["status"] = status
    return item


def response(*items, status="completed", usage=True, reason=None):
    data = dict(id="resp_test", object="response", created_at=0, model="offline", output=list(items),
                parallel_tool_calls=True, tool_choice="auto", tools=[])
    if status is not None:
        data["status"] = status
    if reason is not None:
        data["incomplete_details"] = {"reason": reason}
    if usage:
        data["usage"] = dict(input_tokens=31, output_tokens=128, total_tokens=159,
                             input_tokens_details={"cached_tokens": 0, "cache_write_tokens": 0},
                             output_tokens_details={"reasoning_tokens": 0})
    return Response.model_validate(data)


def adapter(client):
    config = ModelConfig(provider="openai", model="offline", max_output_tokens=128)
    return OpenAIResponsesAdapter(config, client=client)


@pytest.mark.parametrize("top,item", [("incomplete", "completed"), ("completed", "incomplete"),
                                      (None, "incomplete"), ("in_progress", "completed"), ("completed", "in_progress")])
def test_no_partial_submit_even_with_valid_json(top, item):
    result = response(call("submit_result", '{"summary":"synthetic-marker"}', item), status=top)
    with pytest.raises(ModelError) as caught:
        adapter(object()).parse_response(result)
    error = caught.value
    assert not error.retryable and "synthetic-marker" not in error.message
    assert error.usage == Usage(model_calls=1, input_tokens=31, output_tokens=128)


@pytest.mark.parametrize("status", ["completed", None])
def test_complete_or_legacy_submit_at_cap_is_valid(status):
    result = response(call("submit_result", '{"summary":"done"}', status), status=status)
    step = adapter(object()).parse_response(result)
    assert step.kind is StepKind.CANDIDATE_RESULT and step.candidate.summary == "done"
    assert step.usage.output_tokens == 128


def test_unfinished_text_cannot_become_a_candidate():
    item = dict(type="message", id="msg_1", role="assistant", status="incomplete",
                content=[dict(type="output_text", text="synthetic-marker", annotations=[])])
    with pytest.raises(ModelError, match="incomplete"):
        adapter(object()).parse_response(response(item))


def test_provider_failure_still_uses_the_normal_error_path():
    with pytest.raises(ModelError, match="response failed") as caught:
        adapter(object()).parse_response(response(status="failed", usage=False))
    assert caught.value.retryable and caught.value.details["responded"]


@pytest.mark.parametrize("inputs,outputs", [(31, None), (None, 128), (True, 128), (-1, 128), (31, 0)])
def test_only_complete_token_counts_replace_the_reservation(inputs, outputs):
    usage = SimpleNamespace(input_tokens=inputs, output_tokens=outputs)
    with pytest.raises(ModelError) as caught:
        adapter(object()).parse_response(SimpleNamespace(status="incomplete", usage=usage, output=[]))
    if outputs == 0:
        assert caught.value.usage == Usage(model_calls=1, input_tokens=31)
    else:
        assert caught.value.usage is None and caught.value.details["responded"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["complete", "top", "last", "missing_usage", "submit"])
async def test_runner_charges_once_before_any_incomplete_batch_can_act(case):
    first = response(call(), status="incomplete" if case == "top" else "completed")
    if case == "submit":
        first = response(call("submit_result", '{"summary":"synthetic-marker"}', "incomplete"))
    elif case in {"last", "missing_usage"}:
        first = response(call(), call("files_read", '{"path":', "incomplete"), usage=case != "missing_usage")
    requests = 0

    async def create(**request):
        nonlocal requests
        requests += 1
        if requests == 1:
            return first
        draft = next((ref for ref, blob in h.store.content.items() if blob == b"synthetic-marker"), "absent")
        return response(call("submit_result", json.dumps({"summary": "done", "artifacts": {"draft": draft}})))

    h = Harness([], model=adapter(SimpleNamespace(responses=SimpleNamespace(create=create))), measure_model_calls=True)
    outcome = await h.run()
    charged = await h.usage()
    actions = await h.repos.actions.list_for_task(h.task.id)
    events = await h.events(EventType.MODEL_CALL)
    assert not await h.repos.usage.open_reservations(h.task.id)
    if case == "complete":
        assert outcome.status is TaskStatus.SUCCEEDED and requests == 2
        assert [c.tool for c in h.gateway.calls] == ["artifacts.write"]
        assert len(actions) == len(h.verifier.seen) == 1
        return
    assert not actions and not h.gateway.calls and not h.verifier.seen
    assert outcome.status is TaskStatus.FAILED and outcome.error.code is ErrorCode.MODEL_ERROR
    assert not outcome.error.retryable and requests == len(events) == charged.model_calls == 1
    assert not charged.tool_calls and not outcome.result_ref
    assert all(b"synthetic-marker" not in content for content in h.store.content.values())
    record = events[0].payload
    assert record["step_kind"] is None and "incomplete" in record["error"]
    budget = record["measurement"]["budget"]
    assert budget["settled"] == charged.model_dump()
    if case == "missing_usage":
        assert budget["source"] == "reserved_on_no_response" and budget["reserved"] == budget["settled"]
        assert charged.input_tokens > 0 and charged.output_tokens == 128
    else:
        assert budget["source"] == "adapter_usage"
        assert charged == Usage(model_calls=1, input_tokens=31, output_tokens=128)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["max_output_tokens", "content_filter", "other", "item", "empty", "reasoning_only"])
async def test_worker_reports_only_safe_incomplete_reasons(case):
    empty = case in ("empty", "reasoning_only")
    if empty:
        output = [] if case == "empty" else [dict(type="reasoning", id="opaque", summary=[])]
        reply = response(*output)
    elif case == "item":
        reply = response(call(), call("files_read", '{"path":', "incomplete"))
    elif case == "other":
        # Simulate a relay returning an out-of-schema value, without interpolating it into an error.
        details = SimpleNamespace(reason="max_output_tokens\nsynthetic-marker", message="synthetic-marker")
        reply = response(call(), status="incomplete").model_copy(update={"incomplete_details": details})
    else:
        reply = response(call(), status="incomplete", reason=case)

    requests = 0

    async def create(**request):
        nonlocal requests
        requests += 1
        return reply

    h = Harness([], model=adapter(SimpleNamespace(responses=SimpleNamespace(create=create))))
    agents = AgentRegistry.builtin()
    tasks = TaskService(h.repos.tasks, HarnessConfig(), artifacts=h.store, agents=agents, clock=h.clock, after_commit=[])
    origin = TaskOrigin(agent_role=AgentRole.MAIN, agent_profile_ref="main@1", run_lane=RunLane.FOREGROUND,
                        trigger_type=TriggerType.USER)
    request = TaskRequest(request_key="offline", goal="Draft a note", capability_ref="document_draft@1")
    h.task = await tasks.create(request, ACTOR, origin)
    instructions = StaticInstructions({agents.resolve_ref(origin.agent_profile_ref).instructions_ref: "Draft a note."})
    builder = SimpleContextBuilder(h.repos, instructions=instructions,
                                   tools=StaticToolCatalog([READ, WRITE]), clock=h.clock,
                                   recomputer=NoRecompute(), memory=NoMemory())
    report = await Worker(tasks, builder, h.runner, agents, clock=h.clock).run_once()
    task = await tasks.get(h.task.scope_id, h.task.id)
    events = await h.events(EventType.MODEL_CALL)
    assert report.committed and report.status is task.status is TaskStatus.FAILED
    assert task.error.code is ErrorCode.MODEL_ERROR and task.error.retryable is empty
    assert report.error == f"{task.error.code}: {task.error.message}"
    assert all(e.payload["error"] == task.error.message for e in events)
    assert all("synthetic-marker" not in e.model_dump_json() for e in events)
    assert all(b"synthetic-marker" not in content for content in h.store.content.values())
    assert not h.gateway.calls and not h.verifier.seen and not await h.repos.actions.list_for_task(task.id)
    assert requests == len(events) == (3 if empty else 1)
    assert task.usage == Usage(model_calls=requests, input_tokens=31 * requests, output_tokens=128 * requests)
    assert not await h.repos.usage.open_reservations(task.id)
    if empty:
        assert "neither text nor tool calls" in task.error.message
    else:
        assert task.error.message == f"model response incomplete [{case}]; entire output discarded"
