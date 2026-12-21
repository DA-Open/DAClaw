"""Offline accounting at the adapter/Runner boundary, including ledger disposition."""
import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from harness.contracts import ErrorCode, EventType, Limits, ModelCallRecord, TaskStatus, Usage, VerificationStatus
from harness.runtime.models import AnthropicMessagesAdapter, ModelConfig, OpenAIChatAdapter, OpenAIResponsesAdapter
from harness.workflow_costs import _record

from .test_model_adapters import HISTORY, bundle
from .test_runner import Harness

pytestmark = pytest.mark.asyncio


class Piece(dict):
    def model_dump(self, **kwargs):
        return dict(self)


def reply(protocol, usage, kind="ok"):
    tool = kind == "tool"
    args = {"name": "draft", "content": "synthetic"}
    if protocol == "chat":
        m = Piece(content="ok")
        if tool:
            m["tool_calls"] = [{"id": "ab", "type": "function",
                                "function": {"name": "artifacts_write", "arguments": json.dumps(args)}}]
        choices = [NS(message=m, finish_reason="tool_calls" if tool else "stop")] if kind != "failed" else []
        return NS(choices=choices, usage=usage)
    if protocol == "responses":
        item = (Piece(type="function_call", name="artifacts_write", call_id="ab", arguments=json.dumps(args))
                if tool else Piece(type="message", content=[dict(type="output_text", text="ok")]))
        return NS(status="failed" if kind == "failed" else "completed", output=[item], usage=usage)
    block = (Piece(type="tool_use", name="artifacts_write", id="ab", input=args)
             if tool else Piece(type="text", text="ok"))
    return NS(content=[] if kind == "failed" else [block], stop_reason="end_turn", usage=usage)


def adapter(protocol, *replies):
    requests = []

    async def create(**kw):
        requests.append(kw)
        result = replies[len(requests) - 1]
        if isinstance(result, BaseException):
            raise result
        return result

    stub = NS(create=create)
    client = NS(chat=NS(completions=stub), responses=stub, messages=stub)
    cls = {"chat": OpenAIChatAdapter, "responses": OpenAIResponsesAdapter, "messages": AnthropicMessagesAdapter}[protocol]
    provider = "anthropic" if protocol == "messages" else "openai"
    return cls(ModelConfig(provider, "offline", max_output_tokens=512), client=client), requests


def counts(protocol, value=31):
    if protocol == "chat":
        return NS(prompt_tokens=value, completion_tokens=3, prompt_tokens_details={"cached_tokens": 8})
    if protocol == "messages":
        return NS(input_tokens=value, output_tokens=3, cache_read_input_tokens=10, cache_creation_input_tokens=6)
    return NS(input_tokens=value, output_tokens=3, output_tokens_details={"reasoning_tokens": 2})


async def exercise(protocol, replies, measured=True):
    model, requests = adapter(protocol, *replies)
    h = Harness([], model=model, measure_model_calls=measured, verify=VerificationStatus.PASSED)
    outcome = await h.run()
    await h.commit()
    events = [e.payload for e in await h.events(EventType.MODEL_CALL)]
    assert len(requests) == len(events) == len({e["call_id"] for e in events})
    assert not await h.repos.usage.open_reservations(h.task.id)
    assert all(_record(e) is not None for e in events)
    print(protocol, outcome.status, "measured", measured, "requests", len(requests), "ledger", await h.usage(),
          "sources", [e.get("measurement", {}).get("budget", {}).get("source", e.get("usage_source")) for e in events])
    return h, events


@pytest.mark.parametrize("protocol", ["chat", "responses", "messages"])
@pytest.mark.parametrize("measured", [False, True])
async def test_success_without_usage_executes_then_charges_once(protocol, measured):
    h, events = await exercise(protocol, [reply(protocol, None, "tool"), reply(protocol, counts(protocol))], measured)
    assert h.outcome.status == TaskStatus.SUCCEEDED and [c.tool for c in h.gateway.calls] == ["artifacts.write"]
    first, final = events
    assert ("measurement" in first) == measured
    assert first.get("usage_source") == "reserved_on_missing_usage"
    assert "usage_source" not in final
    reserve = Usage(model_calls=1, input_tokens=(await h.events(EventType.CONTEXT_BUILT))[0].payload["sizes"]["est_tokens"],
                    output_tokens=512)
    actual = Usage(model_calls=1, input_tokens=47 if protocol == "messages" else 31, output_tokens=3)
    assert Usage.model_validate(first["usage"]) == reserve
    assert Usage.model_validate(final["usage"]) == actual
    assert await h.usage() == reserve + actual + Usage(tool_calls=1)
    if measured:
        b = first["measurement"]["budget"]
        assert b["reserved"] == b["settled"] == first["usage"] and b["source"] == first["usage_source"]
    assert ModelCallRecord.model_validate(final).usage == actual


@pytest.mark.parametrize("protocol", ["chat", "responses", "messages"])
@pytest.mark.parametrize("value", [-1, True, "4", None, 2.5, "absent", "zeros"])
async def test_invalid_or_partial_keeps_output_and_reserves(protocol, value):
    usage = counts(protocol, value)
    if value == "zeros":
        usage = NS(prompt_tokens=0, completion_tokens=0, input_tokens=0, output_tokens=0)
    if value == "absent":
        delattr(usage, "prompt_tokens" if protocol == "chat" else "input_tokens")
    h, (event,) = await exercise(protocol, [reply(protocol, usage)])
    assert h.outcome.status == TaskStatus.SUCCEEDED
    b = event["measurement"]["budget"]
    assert b["source"] == "reserved_on_missing_usage" and b["settled"] == b["reserved"] == (await h.usage()).model_dump()


@pytest.mark.parametrize("protocol", ["chat", "responses", "messages"])
@pytest.mark.parametrize("missing", [False, True])
async def test_retries_are_distinct_no_tools_on_error(protocol, missing):
    invalid = reply(protocol, None if missing else counts(protocol), "failed")
    h, events = await exercise(protocol, [invalid] * 3)
    assert h.outcome.status == TaskStatus.FAILED and not h.gateway.calls and not h.verifier.seen
    assert len(events) == (await h.usage()).model_calls == 3
    for event in events:
        b = event["measurement"]["budget"]
        if missing:
            assert b["source"] == "reserved_on_missing_usage" and b["settled"] == b["reserved"]
        else:
            assert b["source"] == "adapter_usage"
            assert b["settled"] == Usage(model_calls=1, input_tokens=47 if protocol == "messages" else 31,
                                         output_tokens=3).model_dump()
    assert await h.usage() == sum((Usage.model_validate(e["measurement"]["budget"]["settled"]) for e in events), Usage())


async def test_cache_presence_and_zero_output():
    a = NS(input_tokens=8, output_tokens=0)
    h, _ = await exercise("messages", [reply("messages", a)])
    assert await h.usage() == Usage(model_calls=1, input_tokens=8)
    a.cache_read_input_tokens = 20
    for value in (None, 0):
        a.cache_creation_input_tokens = value
        h, _ = await exercise("messages", [reply("messages", a)])
        assert await h.usage() == Usage(model_calls=1, input_tokens=28)
    for value in (False, -2, "1"):
        a.cache_creation_input_tokens = value
        h, (event,) = await exercise("messages", [reply("messages", a)])
        assert h.outcome.status == TaskStatus.SUCCEEDED
        assert event["measurement"]["budget"]["source"] == "reserved_on_missing_usage"


async def test_chat_standalone_estimate_survives():
    a, _ = adapter("chat", reply("chat", None))
    result = await a.next_step(bundle(HISTORY))
    assert result.usage.input_tokens > 0 and result.usage.output_tokens > 0
    assert result.usage_unavailable


async def test_cancellation_during_dispatch():
    a, _ = adapter("chat", asyncio.CancelledError())
    h = Harness([], model=a)
    with pytest.raises(asyncio.CancelledError):
        await h.run()
    assert not await h.repos.usage.open_reservations(h.task.id)
    assert (await h.usage()).model_calls == 1 and (await h.usage()).output_tokens == 512
    assert not h.gateway.calls


async def test_cancel_before_dispatch_releases(monkeypatch):
    a, requests = adapter("chat", reply("chat", None))
    h = Harness([], model=a)
    store = h.runner._store_json

    async def cancel(task, kind, payload):
        if kind == "model_input":
            raise asyncio.CancelledError()
        return await store(task, kind, payload)

    monkeypatch.setattr(h.runner, "_store_json", cancel)
    with pytest.raises(asyncio.CancelledError):
        await h.run()
    assert not requests and not await h.repos.usage.open_reservations(h.task.id)
    assert await h.usage() == Usage()


@pytest.mark.parametrize("status,body,source", [
    (401, None, "released"),
    (500, None, "reserved_on_missing_usage"),
    (400, {"usage": {"prompt_tokens": 71}}, "reserved_on_missing_usage"),
    (500, {"usage": {"prompt_tokens": 71, "completion_tokens": 9}}, "adapter_usage"),
])
async def test_http_billing_precedes_rejection(status, body, source):
    import httpx
    import openai

    request = httpx.Request("POST", "https://invalid.example")
    exc = openai.APIStatusError("offline", response=httpx.Response(status, request=request), body=body)
    h, events = await exercise("chat", [exc, reply("chat", counts("chat"))] if status == 500 else [exc])
    budget = events[0]["measurement"]["budget"]
    assert budget["source"] == source
    if source == "adapter_usage":
        assert await h.usage() == Usage(model_calls=2, input_tokens=102, output_tokens=12)
    elif source == "released":
        assert await h.usage() == Usage()
    else:
        assert budget["reserved"] == budget["settled"]


@pytest.mark.parametrize("enabled", [True, False])
async def test_sdk_preserves_invalid_counter_for_budget(monkeypatch, enabled):
    import httpx

    from .test_model_transport import call, chat_body, config, install_mock

    body = chat_body({"prompt_tokens": "41", "completion_tokens": 3, "total_tokens": 44})
    install_mock(monkeypatch, lambda _: httpx.Response(200, json=body))
    a = OpenAIChatAdapter(config(), env={"TEST_A2_KEY": "offline"})
    async with a._client:
        outcome, event = await call(a, enabled=enabled)
    assert outcome.status == TaskStatus.SUCCEEDED
    assert event.payload.get("usage_source") == "reserved_on_missing_usage"
    if enabled:
        assert event.payload["measurement"]["native_usage"]["fields"]["prompt_tokens"]["status"] == "invalid"



@pytest.mark.parametrize("code,exhausted", [
    ("insufficient_quota", True), ("credit_balance_exhausted", True), ("rate_limit_exceeded", False),
])
async def test_sdk_error_keeps_billing_and_only_a_trusted_exhaustion_signal(monkeypatch, code, exhausted):
    import httpx

    from harness.runtime.models import ModelError
    from .test_model_transport import config, install_mock

    body = {
        "error": {"code": code, "message": "private text insufficient_quota"},
        "usage": {"prompt_tokens": 23, "completion_tokens": 2},
    }
    install_mock(monkeypatch, lambda _: httpx.Response(429, json=body))
    model = OpenAIChatAdapter(config(max_retries=0), env={"TEST_A2_KEY": "offline"})
    async with model._client:
        with pytest.raises(ModelError) as caught:
            await model.next_step(bundle(HISTORY))
    assert caught.value.usage == Usage(model_calls=1, input_tokens=23, output_tokens=2)
    assert "private text" not in caught.value.message
    assert ("insufficient_quota" in caught.value.message) == exhausted
    assert caught.value.retryable != exhausted


async def test_fit_charge_blocks_retry_and_duplicate_settlement():
    model, calls = adapter("chat", reply("chat", None, "failed"))
    h = Harness([], model=model, limits=Limits(max_total_tokens=1050), measure_model_calls=True)
    result = await h.run()
    assert result.error.code == ErrorCode.BUDGET_EXHAUSTED and len(calls) == 1
    event, = await h.events(EventType.MODEL_CALL)
    key = event.payload["call_id"]
    assert key.endswith(".fit")
    b = event.payload["measurement"]["budget"]
    assert b["settled"] == b["reserved"] == (await h.usage()).model_dump()
    assert b["settled"]["output_tokens"] == calls[0]["max_completion_tokens"]
    assert (await h.usage()).total_tokens == h.limits.max_total_tokens
    await h.runner._budget.settle(key, Usage(input_tokens=1), h.clock())
    assert (await h.usage()).total_tokens == h.limits.max_total_tokens
    assert not await h.repos.usage.open_reservations(h.task.id)


async def test_cancellation_after_charge_does_not_rebill(monkeypatch):
    model, calls = adapter("responses", reply("responses", counts("responses"), "tool"))
    h = Harness([], model=model)
    store = h.runner._store_json

    async def cancel(task, kind, payload):
        if kind == "model_output":
            raise asyncio.CancelledError()
        return await store(task, kind, payload)

    monkeypatch.setattr(h.runner, "_store_json", cancel)
    with pytest.raises(asyncio.CancelledError):
        await h.run()
    assert len(calls) == 1 and not h.gateway.calls
    assert await h.usage() == Usage(model_calls=1, input_tokens=31, output_tokens=3)
    assert not await h.repos.usage.open_reservations(h.task.id)
