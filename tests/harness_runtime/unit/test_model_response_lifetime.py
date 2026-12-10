"""Fault injection at the SDK response observation boundary."""

import asyncio
import gc
import weakref
from types import SimpleNamespace

import httpx
import pytest

from harness.runtime import model_measurement
from harness.runtime.model_measurement import CallObservation, observe_call, observe_sdk
from harness.runtime.models import ModelError


def _request():
    return httpx.Request("POST", "https://test.invalid/v1/chat/completions")


def _response(request, *, content=b'{"id":"reply","usage":{"prompt_tokens":1}}', status=200):
    return httpx.Response(status, request=request, headers={"x-request-id": "req_reply"}, content=content)


def _retain_candidate(observation):
    request = _request()
    response = _response(request)
    observation.dispatch(request)
    observation.headers(request, response)
    return weakref.ref(response)


def _assert_unknown(observation):
    assert observation.native_usage is None
    assert observation.attribution() == "unknown"
    assert observation._candidate is None


def test_only_buffered_bounded_sdk_bytes_are_examined(monkeypatch):
    def unexpected_parse(_):
        pytest.fail("oversized or unread SDK body reached JSON parsing")

    class UnreadStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail("observation read an HTTP stream")
            yield b""

    monkeypatch.setattr(model_measurement, "json", SimpleNamespace(loads=unexpected_parse))
    for body in ("unconsumed", "consumed_without_buffer", "oversized"):
        observation = CallObservation("scope", "actor")
        with observe_call(observation):
            observe_sdk(object(), "openai_chat")
            request = _request()
            if body == "oversized":
                response = _response(request, content=b"x" * (1024 * 1024 + 1))
            else:
                response = httpx.Response(200, request=request, stream=UnreadStream(), headers={"x-request-id": "req_reply"})
                response.is_stream_consumed = body == "consumed_without_buffer"
            observation.dispatch(request)
            observation.headers(request, response)
            observation.sdk_usage(SimpleNamespace(id="reply", _request_id="req_reply"))
            _assert_unknown(observation)


@pytest.mark.parametrize("content", [b"{", b"[]", b'{"id":"reply"}', b'{"id":"reply","usage":null}', b'{"id":"reply","usage":42}'])
def test_malformed_or_missing_native_usage_stays_unknown(content):
    observation = CallObservation("scope", "actor")
    with observe_call(observation):
        observe_sdk(object(), "openai_chat")
        request = _request()
        response = _response(request, content=content)
        observation.dispatch(request)
        observation.headers(request, response)
        observation.sdk_usage(SimpleNamespace(id="reply", _request_id="req_reply"))
        assert observation.native_usage is None or observation.native_usage.status == "unknown"
        assert observation.attribution() == "unknown"
        assert observation._candidate is None


@pytest.mark.parametrize("request_id", [None, "req_conflict"])
def test_unanchored_or_conflicting_sdk_response_does_not_access_content(request_id):
    class ProtectedContent(httpx.Response):
        @property
        def content(self):
            pytest.fail("measurement accessed an unproven candidate's body")

    observation = CallObservation("scope", "actor")
    with observe_call(observation):
        observe_sdk(object(), "openai_chat")
        request = _request()
        observation.dispatch(request)
        response = ProtectedContent(
            200, request=request, stream=httpx.ByteStream(b""), headers={"x-request-id": "req_reply"},
        )
        response.is_stream_consumed = True
        observation.headers(request, response)
        observation.sdk_usage(SimpleNamespace(id=None, _request_id=request_id))
        _assert_unknown(observation)


def test_retry_clears_candidate_and_error_status_does_not_retain_a_response():
    observation = CallObservation("scope", "actor")
    with observe_call(observation):
        observe_sdk(object(), "openai_chat")
        previous = _retain_candidate(observation)
        assert previous() is not None

        request = _request()
        observation.dispatch(request)
        gc.collect()
        assert previous() is None
        final = _response(request, status=500)
        failed = weakref.ref(final)
        observation.headers(request, final)
        del final
        gc.collect()
        assert failed() is None
        _assert_unknown(observation)


def test_normal_sdk_observation_consumes_its_candidate_reference():
    observation = CallObservation("scope", "actor")
    with observe_call(observation):
        observe_sdk(object(), "openai_chat")
        response = _retain_candidate(observation)
        assert response() is not None
        observation.sdk_usage(SimpleNamespace(id="reply", _request_id="req_reply"))
        assert observation.attribution() == "terminal_attempt"
        gc.collect()
        assert response() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error_class", [ModelError, asyncio.CancelledError])
async def test_error_and_cancellation_release_the_sdk_response_reference(error_class):
    observation = CallObservation("scope", "actor")
    with pytest.raises(error_class):
        with observe_call(observation):
            observe_sdk(object(), "openai_chat")
            response = _retain_candidate(observation)
            assert response() is not None
            await asyncio.sleep(0)
            raise error_class("synthetic provider detail")
    gc.collect()
    assert response() is None
    _assert_unknown(observation)
    assert observe_sdk(object(), "openai_chat") is None
