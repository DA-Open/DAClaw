"""Observe PersonalModel through its actual restricted HTTPX path without egress."""

import json

import httpx
import pytest

from harness.contracts import EventType, TaskStatus, Usage, VerificationStatus
from harness.runtime.models import personal

from .test_runner import Harness

pytestmark = pytest.mark.asyncio

PROVIDER = "https://models-private.example/protected-prefix/v1"
TEST_PROVIDER = "http://127.0.0.1:54321/v1"
KEY = "synthetic-private-personal-key"
MODEL = "synthetic-personal-model"
REPLY = "synthetic-private-personal-reply"
REQUEST_ID = "req_0123456789abcdef0123456789abcdef"


def _model(endpoint=TEST_PROVIDER, cls=personal.PersonalModel):
    return cls(
        {"base_url": endpoint, "model": MODEL, "api_key": KEY},
        endpoint if endpoint == TEST_PROVIDER else None,
    )


def _completion(usage, *, reply=REPLY):
    return {
        "id": "chatcmpl-synthetic",
        "object": "chat.completion",
        "model": MODEL,
        "created": 1,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": reply}}],
        "usage": usage,
    }


@pytest.mark.parametrize("reasoning_details", [{}, {"reasoning_tokens": None}])
async def test_personal_measurement_uses_raw_native_fields_and_protects_request_metadata(monkeypatch, reasoning_details):
    raw_usage = {
        "prompt_tokens": 12,
        "completion_tokens": "3",
        "total_tokens": 15,
        "prompt_tokens_details": {"cached_tokens": 0, "private_extra": KEY.replace("-", "_")},
        "completion_tokens_details": reasoning_details,
    }
    requests = []

    async def resolve(url):
        assert str(url) == PROVIDER + "/chat/completions"
        return "8.8.8.8"

    async def send(transport, request):
        requests.append(request)
        assert request.method == "POST"
        assert request.url.host == "8.8.8.8"
        assert request.headers["Host"] == "models-private.example"
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        assert request.extensions["sni_hostname"] == "models-private.example"
        assert not any("attempt" in field or "measurement" in field for field in request.headers)
        assert json.loads(request.content).keys() == {"model", "messages", "max_tokens", "tools"}
        return httpx.Response(
            200, json=_completion(raw_usage),
            headers={"x-request-id": REQUEST_ID, "x-private-header": "synthetic-private-header"},
        )

    monkeypatch.setattr(personal, "resolve_address", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    model = _model(PROVIDER)
    h = Harness([], model=model, measure_model_calls=True, verify=VerificationStatus.PASSED)
    assert (await h.run()).status is TaskStatus.SUCCEEDED
    assert len(requests) == 1
    event, = await h.events(EventType.MODEL_CALL)
    metrics = event.payload["measurement"]
    assert metrics["budget"]["source"] == "reserved_on_missing_usage"
    assert (await h.usage()).model_dump() == metrics["budget"]["reserved"] == metrics["budget"]["settled"]
    assert metrics["native_usage_attribution"] == "terminal_attempt"
    transport = metrics["transport"]
    assert transport["status"] == "observed" and transport["dispatch_count_lower_bound"] == 1
    attempt, = transport["attempts"]
    assert attempt["attempt"] == 1 and attempt["response_status"] == 200
    assert attempt["headers_latency_ms"] >= 0
    assert attempt["elapsed_ms"] >= attempt["headers_latency_ms"]
    assert attempt["request_id"] and attempt["request_id"] != REQUEST_ID
    assert attempt["native_usage"] == metrics["native_usage"]
    fields = metrics["native_usage"]["fields"]
    assert fields["prompt_tokens"] == {"status": "reported", "value": 12}
    assert fields["completion_tokens"] == {"status": "invalid", "reason": "not_integer"}
    assert fields["prompt_tokens_details.cached_tokens"] == {"status": "reported", "value": 0}
    assert fields["completion_tokens_details.reasoning_tokens"] == (
        {"status": "invalid", "reason": "null"} if reasoning_details else {"status": "absent"}
    )
    for secret in (KEY, PROVIDER, "models-private.example", "protected-prefix", "8.8.8.8", MODEL, REPLY, REQUEST_ID,
                   "synthetic-private-header", "private_extra"):
        assert secret not in json.dumps(metrics)


@pytest.mark.parametrize("error_type,reason", [(httpx.ReadTimeout, "timeout"), (httpx.ReadError, "http_error")])
async def test_personal_body_failure_is_charged_once_without_extra_reads(monkeypatch, error_type, reason):
    class BrokenBody(httpx.AsyncByteStream):
        reads = 0

        async def __aiter__(self):
            self.reads += 1
            yield b'{"choices":'
            raise error_type("synthetic-private-stream-error")

    bodies = []

    async def send(transport, request):
        body = BrokenBody()
        bodies.append(body)
        return httpx.Response(200, stream=body)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    h = Harness([], model=_model(), measure_model_calls=True)
    assert (await h.run()).status is TaskStatus.FAILED
    events = await h.events(EventType.MODEL_CALL)
    assert len(events) == 3 and [body.reads for body in bodies] == [1, 1, 1]
    assert await h.usage() == sum(
        (Usage.model_validate(e.payload["measurement"]["budget"]["reserved"]) for e in events), Usage()
    )
    for event in events:
        metrics = event.payload["measurement"]
        assert metrics["budget"]["status"] == "settled"
        assert metrics["budget"]["source"] == "reserved_on_no_response"
        assert metrics["budget"]["settled"] == metrics["budget"]["reserved"]
        assert metrics["native_usage"]["status"] == "unknown"
        assert metrics["native_usage_attribution"] == "unknown"
        attempt, = metrics["transport"]["attempts"]
        assert attempt["response_status"] == 200
        assert attempt["stream_error"] == reason
        assert attempt["elapsed_ms"] >= attempt["headers_latency_ms"]
        assert "synthetic-private-stream-error" not in json.dumps(metrics)


async def test_personal_helpers_in_the_same_runner_call_are_not_observed(monkeypatch):
    class CallsHelpers(personal.PersonalModel):
        async def next_step(self, context, *, max_output_tokens=None):
            step = await super().next_step(context, max_output_tokens=max_output_tokens)
            await self.check()
            assert await self.complete_text("Scheduled check", "Reply OK") == REPLY
            return step

    attempts_on_wire = []

    async def send(transport, request):
        attempts_on_wire.append(request)
        return httpx.Response(200, json=_completion({
            "prompt_tokens": len(attempts_on_wire), "completion_tokens": 2, "total_tokens": 3,
        }))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    h = Harness([], model=_model(cls=CallsHelpers), measure_model_calls=True, verify=VerificationStatus.PASSED)
    assert (await h.run()).status is TaskStatus.SUCCEEDED
    assert len(attempts_on_wire) == 3
    event, = await h.events(EventType.MODEL_CALL)
    metrics = event.payload["measurement"]
    assert metrics["transport"]["dispatch_count_lower_bound"] == 1
    assert metrics["native_usage"]["fields"]["prompt_tokens"] == {"status": "reported", "value": 1}


async def test_personal_reply_echoing_credentials_never_reaches_native_usage_capture(monkeypatch):
    async def send(transport, request):
        return httpx.Response(200, json=_completion({
            "prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7,
        }, reply=KEY))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    h = Harness([], model=_model(), measure_model_calls=True)
    outcome = await h.run()
    assert outcome.status is TaskStatus.FAILED and "返回了敏感内容" in outcome.error.message
    event, = await h.events(EventType.MODEL_CALL)
    metrics = event.payload["measurement"]
    assert metrics["native_usage"]["status"] == "unknown"
    assert metrics["transport"]["attempts"][0]["response_status"] == 200
    assert KEY not in json.dumps(event.payload, ensure_ascii=False)
