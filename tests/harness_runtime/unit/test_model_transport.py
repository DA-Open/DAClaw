"""Runner measurements through the installed SDKs and HTTPX MockTransport."""

import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest
from openai import AsyncOpenAI

from harness.contracts import Acceptance, EventType, Limits, TaskStatus
from harness.runtime import messages as msg
from harness.runtime.models import (
    AnthropicMessagesAdapter,
    ModelConfig,
    OpenAIChatAdapter,
    OpenAIResponsesAdapter,
)

from ..fakes import MAIN_PROFILE, claimed_task
from .test_model_adapters import anthropic_response, bundle, responses_response
from .test_runner import Harness

pytestmark = pytest.mark.asyncio

BASE_URL = "https://sdk.invalid/private-base/v1"
API_KEY = "synthetic-private-api-key"
USER_TEXT = "synthetic private query"
OUTPUT_TEXT = "synthetic private output"


def config(**overrides):
    return ModelConfig(**({
        "provider": "custom", "base_url": BASE_URL, "model": "sdk-fixture",
        "api_key_env": "TEST_A2_KEY",
    } | overrides))


def chat_body(usage):
    return {
        "id": "chatcmpl-fixture", "object": "chat.completion", "created": 0, "model": "sdk-fixture",
        "choices": [{
            "index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": OUTPUT_TEXT},
        }],
        "usage": usage,
    }


def install_mock(monkeypatch, handler):
    """Keep each SDK's default client; replace only its test network boundary."""
    mock = httpx.MockTransport(handler)

    async def send(_transport, request):
        return await mock.handle_async_request(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)


async def call(adapter, *, enabled=True, goal=USER_TEXT):
    harness = Harness([], model=adapter, measure_model_calls=enabled, limits=Limits(max_model_calls=1))
    harness.task, harness.execution = await claimed_task(
        harness.repos, limits=harness.limits, acceptance=Acceptance(), goal=goal,
    )
    context = bundle([msg.system("Answer the user's request."), msg.user(goal)], tools=())
    context = context.model_copy(update={"task_id": harness.task.id})
    outcome = await harness.runner.run(context, MAIN_PROFILE, harness.execution)
    event, = await harness.events(EventType.MODEL_CALL)
    return outcome, event


class JsonStream(httpx.AsyncByteStream):
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    async def __aiter__(self):
        yield self.payload


def wire(request):
    # Idempotency keys are SDK-generated per logical call when enabled.
    headers = {key: value for key, value in request.headers.items() if key != "idempotency-key"}
    return str(request.url), request.content, headers


async def test_sdk_429_retry_is_observed_without_changing_the_wire_or_existing_hooks(monkeypatch):
    sent = []
    prior_request = []
    prior_response = []
    read_states = []
    original_init = httpx.AsyncClient.__init__

    async def on_request(request):
        prior_request.append(request)

    async def on_response(response):
        prior_response.append(response.status_code)

    def with_hooks(client, *args, **kwargs):
        original_init(client, *args, **kwargs)
        client.event_hooks["request"].append(on_request)
        client.event_hooks["response"].append(on_response)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", with_hooks)

    async def check_body_unread(response):
        read_states.append(response.is_stream_consumed)

    def send(request):
        sent.append(request)
        if len(sent) % 2:
            return httpx.Response(429, headers={
                "x-request-id": "req_a2_retry", "retry-after": "0.001", "content-type": "application/json",
            }, stream=JsonStream({"error": {"message": "slow"}, "usage": {"prompt_tokens": 777}}))
        return httpx.Response(200, headers={
            "x-request-id": "req_a2_success", "content-type": "application/json", "x-private": "raw-header-marker",
        }, stream=JsonStream(chat_body({
            "prompt_tokens": 61, "completion_tokens": 3, "total_tokens": 64,
            "prompt_tokens_details": {"cached_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": None},
        })))

    install_mock(monkeypatch, send)
    adapter = OpenAIChatAdapter(config(), env={"TEST_A2_KEY": API_KEY})
    async with adapter._client:
        adapter._client._client.event_hooks["response"].append(check_body_unread)
        disabled, old_event = await call(adapter, enabled=False)
        enabled, new_event = await call(adapter)

    assert disabled.status is enabled.status is TaskStatus.SUCCEEDED
    assert old_event.payload["usage"] == new_event.payload["usage"]
    assert "measurement" not in old_event.payload
    assert [wire(request) for request in sent[:2]] == [wire(request) for request in sent[2:]]
    assert prior_request == sent and prior_response == [429, 200, 429, 200]
    assert read_states == [False] * 4

    measurement = new_event.payload["measurement"]
    transport = measurement["transport"]
    assert transport["status"] == "observed" and transport["kind"] == "sdk"
    assert transport["dispatch_count_lower_bound"] == 2
    assert not transport["details_truncated"]
    assert transport["route"] and transport["auth_owner"]
    previous, final = transport["attempts"]
    assert [previous["attempt"], final["attempt"]] == [1, 2]
    assert [previous["response_status"], final["response_status"]] == [429, 200]
    assert datetime.fromisoformat(final["dispatched_at"]).tzinfo == timezone.utc
    assert previous["headers_latency_ms"] >= 0 and final["headers_latency_ms"] >= 0
    assert previous["request_id"] and final["request_id"] and previous["request_id"] != final["request_id"]
    assert "native_usage" not in previous
    assert final["native_usage"] == measurement["native_usage"]
    assert measurement["native_usage_attribution"] == "terminal_attempt"
    fields = final["native_usage"]["fields"]
    assert fields["prompt_tokens"] == {"status": "reported", "value": 61}
    assert fields["prompt_tokens_details.cached_tokens"] == {"status": "reported", "value": 0}
    assert fields["completion_tokens_details.reasoning_tokens"] == {"status": "invalid", "reason": "null"}
    serialized = json.dumps(measurement)
    for private in (BASE_URL, "private-base", API_KEY, USER_TEXT, OUTPUT_TEXT, "raw-header-marker",
                    "req_a2_retry", "req_a2_success"):
        assert private not in serialized


class BrokenAfterHeaders(httpx.AsyncByteStream):
    def __init__(self, request):
        self.request = request

    async def __aiter__(self):
        yield b'{"usage": {"prompt_tokens": 777},'
        raise httpx.ReadError("synthetic body read failure", request=self.request)


@pytest.mark.parametrize("headers_received", [False, True], ids=["timeout", "body-read-error"])
async def test_sdk_retries_keep_unknown_usage_and_only_measure_headers_that_arrived(monkeypatch, headers_received):
    sent = []

    def send(request):
        sent.append(request)
        if headers_received:
            return httpx.Response(200, headers={"x-request-id": f"req_failed_{len(sent)}"},
                                  stream=BrokenAfterHeaders(request))
        raise httpx.ReadTimeout("synthetic no response", request=request)

    install_mock(monkeypatch, send)
    adapter = OpenAIChatAdapter(config(), env={"TEST_A2_KEY": API_KEY})
    async with adapter._client:
        outcome, event = await call(adapter)

    assert outcome.status is TaskStatus.FAILED
    measurement = event.payload["measurement"]
    transport = measurement["transport"]
    assert transport["dispatch_count_lower_bound"] == len(sent) == adapter.config.max_retries + 1 == 3
    assert measurement["budget"]["source"] == "reserved_on_no_response"
    assert measurement["native_usage"]["status"] == "unknown"
    assert measurement["native_usage_attribution"] == "unknown"
    for attempt in transport["attempts"]:
        assert "native_usage" not in attempt
        if headers_received:
            assert attempt["response_status"] == 200
            assert attempt["headers_latency_ms"] >= 0
        else:
            assert attempt["response_status"] is None
            assert attempt["headers_latency_ms"] is None


async def test_shared_sdk_client_does_not_mix_concurrent_calls(monkeypatch):
    both_entered = asyncio.Event()
    goals = {"sdk call A": 23, "sdk call B": 46}
    started = []

    async def send(request):
        messages = json.loads(request.content)["messages"]
        goal, = [text for text in goals if any(row["content"] == text for row in messages)]
        started.append(goal)
        if len(started) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), 2)
        tokens = goals[goal]
        return httpx.Response(200, headers={"x-request-id": f"req_concurrent_{tokens}"}, json=chat_body({
            "prompt_tokens": tokens, "completion_tokens": 2, "total_tokens": tokens + 2,
        }))

    install_mock(monkeypatch, send)
    adapter = OpenAIChatAdapter(config(), env={"TEST_A2_KEY": API_KEY})
    async with adapter._client:
        first, second = await asyncio.gather(*(call(adapter, goal=goal) for goal in goals))

    assert len(started) == 2
    ids = []
    for (outcome, event), tokens in zip((first, second), goals.values()):
        assert outcome.status is TaskStatus.SUCCEEDED
        measurement = event.payload["measurement"]
        attempt, = measurement["transport"]["attempts"]
        assert attempt["attempt"] == 1
        assert measurement["native_usage_attribution"] == "terminal_attempt"
        assert attempt["native_usage"]["fields"]["prompt_tokens"]["value"] == tokens
        ids.append(attempt["request_id"])
    assert all(ids) and ids[0] != ids[1]
    assert first[1].task_id != second[1].task_id


async def test_sdk_native_usage_does_not_treat_coerced_zero_as_a_provider_count(monkeypatch):
    reply = chat_body({
        "prompt_tokens": 61, "completion_tokens": 3, "total_tokens": 64,
        "prompt_tokens_details": {"cached_tokens": "0"},
        "completion_tokens_details": {"reasoning_tokens": False},
    })
    install_mock(monkeypatch, lambda _: httpx.Response(200, headers={"x-request-id": "req_bad_usage"}, json=reply))
    adapter = OpenAIChatAdapter(config(), env={"TEST_A2_KEY": API_KEY})
    async with adapter._client:
        outcome, event = await call(adapter)
    assert outcome.status is TaskStatus.SUCCEEDED
    fields = event.payload["measurement"]["native_usage"]["fields"]
    assert fields["prompt_tokens"] == {"status": "reported", "value": 61}
    assert fields["prompt_tokens_details.cached_tokens"] == {"status": "invalid", "reason": "not_integer"}
    assert fields["completion_tokens_details.reasoning_tokens"] == {"status": "invalid", "reason": "not_integer"}


@pytest.mark.parametrize("case", [
    "owned-unmatched", "owned-ambiguous", "owned-ambiguous-without-id", "owned-without-ids",
    "owned-request-conflict", "owned-body-conflict", "injected-opaque",
])
async def test_sdk_final_usage_requires_proof_and_unique_attempt_binding(monkeypatch, case):
    hook_requests = []
    sent = []

    async def on_request(request):
        hook_requests.append(request)

    def send(request):
        sent.append(request)
        headers = {} if case in {"owned-unmatched", "owned-without-ids"} else {"x-request-id": "req_repeated"}
        if case.startswith("owned-ambiguous") and len(sent) == 1:
            return httpx.Response(200, headers=headers, stream=BrokenAfterHeaders(request))
        reply = chat_body({
            "prompt_tokens": 26, "completion_tokens": 3, "total_tokens": 29,
            "prompt_tokens_details": {},
        })
        if case in {"owned-without-ids", "owned-ambiguous-without-id"}:
            del reply["id"]
        return httpx.Response(200, headers=headers, json=reply)

    if case == "injected-opaque":
        http = httpx.AsyncClient(transport=httpx.MockTransport(send), event_hooks={"request": [on_request]})
        sdk = AsyncOpenAI(api_key=API_KEY, base_url=BASE_URL, http_client=http)
        adapter = OpenAIChatAdapter(config(), client=sdk)
    else:
        install_mock(monkeypatch, send)
        adapter = OpenAIChatAdapter(config(), env={"TEST_A2_KEY": API_KEY})
        if case == "owned-request-conflict":
            # Run after the observer so SDK parsing and the recorded header disagree.
            async def change_request_id(response):
                response.headers["x-request-id"] = "req_conflicting"

            adapter._client._client.event_hooks["response"].append(change_request_id)
        if case == "owned-body-conflict":
            create = adapter._client.chat.completions.create

            async def change_parsed_id(**kwargs):
                returned = await create(**kwargs)
                returned.id = "chatcmpl-conflicting"
                return returned

            monkeypatch.setattr(adapter._client.chat.completions, "create", change_parsed_id)
    async with adapter._client:
        outcome, event = await call(adapter)

    assert outcome.status is TaskStatus.SUCCEEDED
    measurement = event.payload["measurement"]
    native = measurement["native_usage"]
    if case in {"owned-unmatched", "owned-ambiguous"}:
        assert measurement["native_usage_attribution"] == "logical_final_unattributed"
        assert native["status"] == "observed"
        assert native["fields"]["prompt_tokens"] == {"status": "reported", "value": 26}
        assert native["fields"]["prompt_tokens_details.cached_tokens"] == {"status": "absent"}
        assert native["fields"]["completion_tokens_details.reasoning_tokens"] == {"status": "absent"}
    else:
        assert measurement["native_usage_attribution"] == "unknown"
        assert native["status"] == "unknown" and not native["fields"]
    transport = measurement["transport"]
    if case == "injected-opaque":
        assert transport["status"] == "opaque"
        assert transport["dispatch_count_lower_bound"] is None
        assert not transport["attempts"]
        assert http.event_hooks == {"request": [on_request], "response": []}
        assert len(hook_requests) == 1
    else:
        assert transport["status"] == "observed"
        attempts = transport["attempts"]
        assert len(attempts) == len(sent)
        assert all("native_usage" not in attempt for attempt in attempts)
        if case.startswith("owned-ambiguous"):
            assert len(attempts) == 2
            assert attempts[0]["request_id"] == attempts[1]["request_id"]
        else:
            assert len(attempts) == 1
            if case in {"owned-unmatched", "owned-without-ids"}:
                assert attempts[0]["request_id"] is None


async def test_sdk_truncated_attempts_preserve_lower_bound_without_assigning_usage(monkeypatch):
    sent = []

    def send(request):
        sent.append(request)
        index = len(sent)
        headers = {"x-request-id": f"req_attempt_{index}"}
        if index <= 32:
            middle = {"error": {"message": "temporary"}, "usage": {"prompt_tokens": 777}}
            return httpx.Response(500, headers=headers | {"retry-after": "0.001"}, json=middle)
        return httpx.Response(200, headers=headers, json=chat_body({
            "prompt_tokens": 26, "completion_tokens": 3, "total_tokens": 29,
        }))

    install_mock(monkeypatch, send)
    adapter = OpenAIChatAdapter(config(max_retries=32), env={"TEST_A2_KEY": API_KEY})
    async with adapter._client:
        outcome, event = await call(adapter)
    assert outcome.status is TaskStatus.SUCCEEDED
    measurement = event.payload["measurement"]
    transport = measurement["transport"]
    assert transport["dispatch_count_lower_bound"] == len(sent) == 33
    assert transport["details_truncated"] is True
    attempts = transport["attempts"]
    assert len(attempts) == 32
    assert attempts[0]["attempt"] == 1 and attempts[-1]["attempt"] == 33
    assert attempts[-1]["response_status"] == 200
    assert measurement["native_usage_attribution"] == "logical_final_unattributed"
    assert measurement["native_usage"]["fields"]["prompt_tokens"] == {"status": "reported", "value": 26}
    assert all("native_usage" not in attempt for attempt in attempts)


@pytest.mark.parametrize(("protocol", "case"), [
    ("openai_responses", "presence"), ("openai_responses", "coercion"), ("openai_responses", "malformed"),
    ("anthropic_messages", "presence"), ("anthropic_messages", "coercion"),
])
async def test_owned_sdk_protocol_preserves_raw_usage_presence_and_types(monkeypatch, protocol, case):
    if protocol == "openai_responses":
        reply = responses_response([{
            "type": "message", "id": "msg_reply", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": OUTPUT_TEXT, "annotations": []}],
        }]).model_dump(mode="json", exclude_unset=True)
        if case == "presence":
            reply["usage"]["output_tokens_details"] = {}
            expected = {
                "input_tokens_details.cached_tokens": {"status": "reported", "value": 0},
                "output_tokens_details.reasoning_tokens": {"status": "absent"},
            }
        elif case == "coercion":
            reply["usage"]["input_tokens_details"]["cached_tokens"] = "0"
            reply["usage"]["output_tokens_details"]["reasoning_tokens"] = False
            expected = {
                "input_tokens_details.cached_tokens": {"status": "invalid", "reason": "not_integer"},
                "output_tokens_details.reasoning_tokens": {"status": "invalid", "reason": "not_integer"},
            }
        else:
            reply["usage"]["input_tokens_details"] = []
            reply["usage"]["output_tokens_details"]["reasoning_tokens"] = -1
            expected = {
                "input_tokens_details.cached_tokens": {"status": "invalid", "reason": "not_object"},
                "output_tokens_details.reasoning_tokens": {"status": "invalid", "reason": "negative"},
            }
        adapter = OpenAIResponsesAdapter(config(protocol=protocol), env={"TEST_A2_KEY": API_KEY})
        header = "x-request-id"
    else:
        reply = anthropic_response([{"type": "text", "text": OUTPUT_TEXT}], stop="end_turn").model_dump(
            mode="json", exclude_unset=True,
        )
        if case == "presence":
            reply["usage"]["cache_creation_input_tokens"] = None
            expected = {
                "cache_read_input_tokens": {"status": "reported", "value": 20},
                "cache_creation_input_tokens": {"status": "invalid", "reason": "null"},
            }
        else:
            reply["usage"].update(cache_read_input_tokens="0", cache_creation_input_tokens=False)
            expected = {
                "cache_read_input_tokens": {"status": "invalid", "reason": "not_integer"},
                "cache_creation_input_tokens": {"status": "invalid", "reason": "not_integer"},
            }
        adapter = AnthropicMessagesAdapter(config(protocol=protocol), env={"TEST_A2_KEY": API_KEY})
        header = "request-id"

    install_mock(monkeypatch, lambda _: httpx.Response(200, headers={header: "req_protocol"}, json=reply))
    async with adapter._client:
        outcome, event = await call(adapter)
    assert outcome.status is TaskStatus.SUCCEEDED
    measurement = event.payload["measurement"]
    assert measurement["native_usage_attribution"] == "terminal_attempt"
    attempt, = measurement["transport"]["attempts"]
    assert attempt["native_usage"]["protocol"] == protocol
    fields = attempt["native_usage"]["fields"]
    assert {field: fields[field] for field in expected} == expected
    if protocol == "anthropic_messages":
        budget = measurement["budget"]
        if case == "presence":
            assert budget["source"] == "adapter_usage"
            assert budget["settled"]["input_tokens"] == reply["usage"]["input_tokens"] + 20
        else:
            assert budget["source"] == "reserved_on_missing_usage"
