"""Optional MODEL_CALL observations built from existing Runner state."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

import httpx

from ..contracts import (
    ModelAttemptMeasurement,
    ModelBudgetMeasurement,
    ModelBudgetSource,
    ModelCallErrorClass,
    ModelCallEstimate,
    ModelCallMeasurement,
    ModelCallMeasurementGap,
    ModelLogicalMeasurement,
    ModelNativeUsage,
    ModelTransportMeasurement,
    ReservationStatus,
    UsageReservation,
    canonical_json,
    utcnow,
)

if TYPE_CHECKING:
    from .models.base import ModelAdapter

_ACTIVE: ContextVar[CallObservation | None] = ContextVar("dara_model_observation", default=None)
_ATTEMPT = "dara_model_attempt"
_MAX_ATTEMPTS = 32
_MAX_USAGE_BODY_BYTES = 1024 * 1024
_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_PROCESS_KEY = secrets.token_bytes(32)


def _identifier(domain: str, parts: object) -> str:
    return hmac.new(_PROCESS_KEY, canonical_json([domain, parts]).encode(), hashlib.sha256).hexdigest()[:32]


@dataclass
class _Attempt:
    ordinal: int
    started_at: datetime
    started: float
    response_status: int | None = None
    headers_latency_ms: int | None = None
    request_id: str | None = None
    elapsed_ms: int | None = None
    stream_error: Literal["timeout", "http_error"] | None = None


class CallObservation:
    """Collect bounded dispatch/header metadata within one logical model call."""

    def __init__(self, scope_id: str, actor_id: str):
        self.owner = _identifier("owner", [scope_id, actor_id])
        self.kind: Literal["sdk", "personal"] | None = None
        self.protocol: str | None = None
        self.hook_owner: object | None = None
        self.route: str | None = None
        self.broken = False
        self.count = 0
        self.attempts: list[_Attempt] = []
        self.native_usage: ModelNativeUsage | None = None
        self.chat_total: int | None = None
        self.usage_attempt: _Attempt | None = None
        self._candidate: tuple[_Attempt, httpx.Response] | None = None

    def dispatch(self, request: httpx.Request) -> None:
        self._candidate = None
        try:
            if self.broken:
                return
            self.count += 1
            attempt = _Attempt(self.count, utcnow(), time.monotonic())
            request.extensions[_ATTEMPT] = (self, attempt)
            if len(self.attempts) < _MAX_ATTEMPTS:
                self.attempts.append(attempt)
            else:
                self.attempts[-1] = attempt
            if self.route is None:
                url = request.url
                self.route = _identifier("origin", [self.owner, url.scheme, url.host, url.port])
        except Exception:
            self.broken = True

    def _attached_attempt(self, request: httpx.Request) -> _Attempt | None:
        marker = request.extensions.get(_ATTEMPT)
        if not isinstance(marker, tuple) or len(marker) != 2 or marker[0] is not self:
            return None
        return marker[1] if isinstance(marker[1], _Attempt) else None

    def _request_id(self, value: object) -> str | None:
        if isinstance(value, str) and _REQUEST_ID.fullmatch(value):
            return _identifier("provider_request", [self.owner, value])
        return None

    def headers(self, request: httpx.Request, response: httpx.Response) -> None:
        self._candidate = None
        try:
            attempt = self._attached_attempt(request)
            if not self.attempts or attempt is not self.attempts[-1] or self.broken:
                self.broken = True
                return
            attempt.response_status = response.status_code
            attempt.headers_latency_ms = int((time.monotonic() - attempt.started) * 1000)
            header = "request-id" if self.protocol == "anthropic_messages" else "x-request-id"
            value = response.headers.get(header)
            if self.kind == "personal" and value is None:
                value = response.headers.get("request-id")
            attempt.request_id = self._request_id(value)
            if self.kind == "sdk" and 200 <= response.status_code < 300:
                self._candidate = (attempt, response)
        except Exception:
            self.broken = True

    def personal_failure(self, reason: Literal["timeout", "http_error"]) -> None:
        if self.attempts:
            self.attempts[-1].stream_error = reason

    def personal_finished(self) -> None:
        if self.attempts:
            last = self.attempts[-1]
            last.elapsed_ms = int((time.monotonic() - last.started) * 1000)

    def personal_usage(self, usage: object, response: httpx.Response) -> None:
        try:
            self.native_usage = ModelNativeUsage.from_report(
                self.protocol, usage if isinstance(usage, Mapping) else None,
            )
            self.usage_attempt = self._attached_attempt(response.request)
        except Exception:
            self.usage_attempt = None

    def sdk_usage(self, response: object) -> None:
        candidate, self._candidate = self._candidate, None
        try:
            if candidate is None or self.broken or self.kind != "sdk" or self.hook_owner is None:
                return
            attempt, http_response = candidate
            if (not self.attempts or attempt is not self.attempts[-1] or attempt.ordinal != self.count
                    or self._attached_attempt(http_response.request) is not attempt
                    or not 200 <= http_response.status_code < 300 or not http_response.is_stream_consumed):
                return

            request_id = self._request_id(getattr(response, "_request_id", None))
            response_id = getattr(response, "id", None)
            has_response_id = isinstance(response_id, str) and bool(response_id)
            if request_id is not None and request_id != attempt.request_id:
                return
            request_is_unique = (
                request_id is not None and self.count == len(self.attempts)
                and sum(a.request_id == request_id for a in self.attempts) == 1
            )
            if not has_response_id and not request_is_unique:
                return

            # Ordinary create() already consumed this body. Unset SDK fields
            # preserve presence but SDK validation can coerce native values.
            raw = http_response.content
            if not isinstance(raw, (bytes, bytearray)) or len(raw) > _MAX_USAGE_BODY_BYTES:
                return
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                return

            if has_response_id and (type(payload.get("id")) is not str or payload["id"] != response_id):
                return

            usage = payload.get("usage")
            # JSON recovery requires an independent total from this same, bound response.
            if self.protocol == "openai_chat" and isinstance(usage, dict) and type(usage.get("total_tokens")) is int:
                self.chat_total = usage["total_tokens"]
            self.native_usage = ModelNativeUsage.from_report(
                self.protocol, usage if isinstance(usage, dict) else None,
            )
            if request_is_unique:
                self.usage_attempt = attempt
        except Exception:
            self.usage_attempt = None

    def transport(self) -> Literal["unknown"] | ModelTransportMeasurement:
        if self.kind is None:
            return "unknown"
        if self.broken or (self.kind == "sdk" and self.hook_owner is not None and not self.count):
            status = "unknown"
        elif self.kind == "personal" or self.hook_owner is not None:
            status = "observed"
        else:
            status = "opaque"
        attribution = self.attribution()
        attempts = [
            ModelAttemptMeasurement(
                attempt=a.ordinal, dispatched_at=a.started_at, response_status=a.response_status,
                headers_latency_ms=a.headers_latency_ms, request_id=a.request_id,
                elapsed_ms=a.elapsed_ms, stream_error=a.stream_error,
                native_usage=self.native_usage if a is self.usage_attempt and attribution == "terminal_attempt" else None,
            )
            for a in self.attempts
        ] if status == "observed" else []
        return ModelTransportMeasurement(
            status=status, kind=self.kind, dispatch_count_lower_bound=self.count if status == "observed" else None,
            attempts=attempts, details_truncated=self.count > _MAX_ATTEMPTS and status == "observed",
            route=self.route, auth_owner=self.owner,
        )

    def attribution(self) -> Literal["terminal_attempt", "logical_final_unattributed", "unknown"] | None:
        if self.kind is None:
            return None
        if self.native_usage is None or self.native_usage.status == "unknown":
            return "unknown"
        if self.usage_attempt is not None and not self.broken:
            return "terminal_attempt"
        return "logical_final_unattributed"


@contextmanager
def observe_call(observation: CallObservation | None) -> Iterator[None]:
    token = _ACTIVE.set(observation)
    try:
        yield
    finally:
        if observation is not None:
            observation._candidate = None
        _ACTIVE.reset(token)


def observe_sdk(hook_owner: object | None, protocol: str) -> CallObservation | None:
    observation = _ACTIVE.get()
    if observation is not None:
        observation.kind = "sdk"
        observation.hook_owner = hook_owner
        observation.protocol = protocol
    return observation


def observe_personal() -> CallObservation | None:
    observation = _ACTIVE.get()
    if observation is not None:
        observation.kind = "personal"
        observation.protocol = "openai_chat"
    return observation


def instrument_owned_sdk(client: object) -> object | None:
    """Append public HTTPX hooks to a Dara-owned SDK client's existing stack."""
    try:
        # The SDKs expose no public accessor for the HTTPX client they own.
        # Guard the lookup; unsupported or externally injected clients stay opaque.
        http = getattr(client, "_client", None)
        if not isinstance(http, httpx.AsyncClient):
            return None
        owner = object()

        async def request_hook(request: httpx.Request) -> None:
            observation = _ACTIVE.get()
            if observation is not None and observation.hook_owner is owner:
                observation.dispatch(request)

        async def response_hook(response: httpx.Response) -> None:
            observation = _ACTIVE.get()
            if observation is not None and observation.hook_owner is owner:
                try:
                    observation.headers(response.request, response)
                except RuntimeError:
                    observation._candidate = None
                    observation.broken = True

        http.event_hooks["request"].append(request_hook)
        http.event_hooks["response"].append(response_hook)
        return owner
    except (AttributeError, KeyError, TypeError):
        return None


@dataclass(frozen=True)
class ModelCallStart:
    started_at: datetime
    context_input_tokens: int
    image_input_allowance: int
    observation: CallObservation

    def finish(
        self, model: ModelAdapter, duration_ms: int, charge: UsageReservation, source: ModelBudgetSource,
        *, error_class: ModelCallErrorClass | None = None,
    ) -> ModelCallMeasurement | ModelCallMeasurementGap:
        try:
            protocol = getattr(model, "protocol", None)
            return ModelCallMeasurement(
                logical=ModelLogicalMeasurement(
                    started_at=self.started_at,
                    duration_ms=duration_ms,
                    outcome="succeeded" if error_class is None else "failed",
                    error_class=error_class,
                ),
                budget=ModelBudgetMeasurement(
                    status=charge.status,
                    source=source if charge.status is not ReservationStatus.RESERVED else "unknown",
                    reserved=charge.reserved,
                    settled=charge.settled,
                ),
                estimate=ModelCallEstimate(
                    context_input_tokens=self.context_input_tokens, image_input_allowance=self.image_input_allowance,
                ),
                native_usage=self.observation.native_usage or ModelNativeUsage.from_report(
                    protocol if isinstance(protocol, str) else None, None,
                ),
                transport=self.observation.transport(),
                native_usage_attribution=self.observation.attribution(),
            )
        except Exception:
            # A diagnostic failure must not replace the model result or the
            # ledger entry. Keep an explicit gap and no exception data.
            return ModelCallMeasurementGap(diagnostic_gap="measurement_unavailable")
