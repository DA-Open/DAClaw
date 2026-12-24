"""A protocol floor or an SDK body override cannot enlarge a model reservation."""
from copy import deepcopy

import pytest

from harness.config import BudgetReminderConfig
from harness.contracts import EventType, Limits, Usage
from harness.runtime import context_sizes, messages as msg
from harness.runtime.budget import ModelBudget
from harness.runtime.models import ModelConfig, ModelError, create_adapter
from harness.runtime.runner import AgentRunner
from harness.storage.memory import InMemoryRepositories
from ..fakes import ACTOR, MAIN_PROFILE, T0, Clock, FakeGateway, FakeVerifier, MemoryArtifactStore, claimed_task
from .test_model_adapters import HISTORY, Recorder, anthropic_adapter, anthropic_response, bundle

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(("provider", "cap", "options"), [
    ("anthropic", 256, {"thinking_budget_tokens": 1536}),
    ("anthropic", 1024, {"thinking_budget_tokens": 1536}),
    ("anthropic", 4096, {"thinking_budget_tokens": 1536, "max_output_tokens": 1024}),
    ("anthropic", 1025, {"thinking_budget_tokens": 1536, "extra_body": {"max_tokens": 256}}),
    ("anthropic", 2048, {"thinking_budget_tokens": 1023}),
    ("openai", 15, {}),
    ("openai", 256, {"max_output_tokens": 15}),
    ("openai", 256, {"extra_body": {"max_output_tokens": 15}}),
    ("deepseek", 0, {}),
    ("anthropic", -1, {}),
    ("openai", 256, {"extra_body": {"max_output_tokens": 257}}),
    ("anthropic", 256, {"extra_body": {"max_tokens": 257}}),
    ("deepseek", 256, {"extra_body": {"max_tokens": 257}}),
    ("deepseek", 256, {"extra_body": {"max_completion_tokens": 257}}),
    ("openai", 256, {"protocol": "openai_chat", "extra_body": {"max_tokens": 257}}),
    ("openai", 256, {"protocol": "openai_chat", "extra_body": {"max_completion_tokens": 257}}),
    ("openai", 256, {"extra_body": {"max_output_tokens": "private-marker"}}),
])
async def test_refused_before_sdk(provider, cap, options):
    client = Recorder(error=AssertionError("SDK should not be called"))
    adapter = create_adapter(ModelConfig(provider, "local", **options), client=client)
    with pytest.raises(ModelError, match="output") as built:
        adapter.build_request(bundle(HISTORY), max_output_tokens=cap)
    with pytest.raises(ModelError) as sent:
        await adapter.next_step(bundle(HISTORY), max_output_tokens=cap)
    assert sent.value.message == built.value.message and "private-marker" not in str(sent.value)
    assert not sent.value.retryable and sent.value.usage is None and not client.requests


@pytest.mark.parametrize(("provider", "field", "cap"), [
    ("openai", "max_output_tokens", 16),
    ("deepseek", "max_tokens", 1),
    ("anthropic", "max_tokens", 1),
])
async def test_lower_or_equal_extension_and_other_options_are_preserved(provider, field, cap):
    extra = {field: cap, "tool_choice": "auto", "top_k": 10}
    adapter = create_adapter(ModelConfig(provider, "local", max_output_tokens=512, extra_body=extra), client=Recorder())
    for reservation in (cap, 256, 1000, None):
        request = adapter.build_request(bundle(HISTORY), max_output_tokens=reservation)
        assert request[field] <= min(512, reservation or 512)
        assert request["extra_body"] == extra and request["tools"]


async def test_thinking_floor_refusal_preserves_native_replay_and_successful_retry_by_caller():
    native = [
        {"type": "thinking", "thinking": "synthetic", "signature": "fixture-signature"},
        {"type": "tool_use", "id": "read1", "name": "files_read", "input": {"path": "a"}},
    ]
    adapter, client = anthropic_adapter(anthropic_response(native), thinking_budget_tokens=1536)
    step = await adapter.next_step(bundle(HISTORY))
    context = bundle([*HISTORY, step.message, msg.tool_result("read1", "files.read", "data")])
    original = deepcopy(context.messages)
    with pytest.raises(ModelError, match="thinking"):
        await adapter.next_step(context, max_output_tokens=256)
    assert len(client.requests) == 1 and context.messages == original
    await adapter.next_step(context, max_output_tokens=1025)
    request = client.requests[-1]
    assert request["messages"][-2]["content"] == native
    assert request["max_tokens"] == 1025 and request["thinking"] == {"type": "enabled", "budget_tokens": 1024}
    assert "temperature" not in request and context.messages == original
    bounded, _ = anthropic_adapter(anthropic_response(native), thinking_budget_tokens=1536,
                                  extra_body={"max_tokens": 1401})
    assert bounded.build_request(context, max_output_tokens=2048)["thinking"]["budget_tokens"] == 1400


@pytest.mark.parametrize(("provider", "options"), [
    ("anthropic", {"thinking_budget_tokens": 1536}),
    ("openai", {"max_output_tokens": 15}),
    ("deepseek", {"extra_body": {"max_tokens": "private-marker"}}),
])
async def test_runner_releases_local_rejection_without_retry(provider, options):
    db = InMemoryRepositories()
    store = MemoryArtifactStore(db)
    client = Recorder(error=AssertionError("unexpected dispatch"))
    adapter = create_adapter(ModelConfig(provider, "local", **options), client=client)
    task, execution = await claimed_task(db, limits=Limits(max_total_tokens=40000))
    context = bundle(HISTORY).model_copy(update={"task_id": task.id})
    before = Usage()
    if provider == "anthropic":
        # Leave exactly 256 output tokens after input. Runner must honor the
        # smaller .fit reservation even with a 4096-token configured maximum.
        budget = ModelBudget(db.usage)
        size = context_sizes.measure(context.messages, context.tool_specs).est_tokens
        prior = await budget.reserve(task, execution.lease.attempt_id, "first", input_tokens=40000-size-512,
                                     max_output_tokens=256, now=T0)
        await budget.settle(prior.call_id, prior.reserved, T0)
        before = prior.reserved
    runner = AgentRunner(db, adapter, FakeGateway(db, store), FakeVerifier(db), store,
                         reminders=BudgetReminderConfig(enabled=False), clock=Clock(), measure_model_calls=True)
    outcome = await runner.run(context, MAIN_PROFILE, execution)
    await db.tasks.commit(execution.lease, outcome, T0)
    saved = await db.tasks.get(ACTOR.scope_id, task.id)
    events = await db.events.list(ACTOR.scope_id, task_id=task.id)
    call, = [e.payload for e in events if e.type == EventType.MODEL_CALL]
    assert saved.status == "failed" and saved.error.code == "model_error" and not saved.error.retryable
    assert not client.requests and saved.usage == before and not await db.usage.open_reservations(task.id)
    assert call["measurement"]["budget"]["source"] == "released"
    if provider == "anthropic":
        assert call["measurement"]["budget"]["reserved"]["output_tokens"] == 256
    assert "private-marker" not in str(events) and "private-marker" not in str(saved.error)
    assert all(b"private-marker" not in blob for blob in store.content.values())
