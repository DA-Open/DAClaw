"""Pieces shared by the model adapters.

An adapter does one model call: neutral transcript in, ``AssistantStep``
out. It reports usage; the Runner charges it. It never runs tools, retries a
whole step or decides whether the task is done.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field, ValidationError

from ...contracts import (
    AnalysisTimeIntent,
    AssistantStep,
    CandidateResult,
    ContextBundle,
    ErrorCode,
    HarnessError,
    PersonalPreferenceProposal,
    StepKind,
    ToolCall,
    ToolSpec,
    Usage,
)
from ..context_sizes import measure
from ..messages import SUBMIT_RESULT, Message, ToolCallPart
from ..model_measurement import CallObservation
from .config import ModelConfig, WireProtocol


class ModelError(HarnessError):
    """A model call that produced no usable step.

    ``retryable`` is True for rate limits, server errors, timeouts and
    malformed answers; the Runner may try the step again within its budget.
    ``usage`` is set when the provider billed the call anyway.
    """

    code = ErrorCode.MODEL_ERROR

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        status_code: int | None = None,
        usage: Usage | None = None,
        **details: Any,
    ) -> None:
        super().__init__(message, status_code=status_code, **details)
        self.retryable = retryable
        self.status_code = status_code
        self.usage = usage


class ModelAdapter(Protocol):
    """``interfaces.ModelAdapter`` plus what the Runner reads for budgeting."""

    model: str
    max_output_tokens: int

    async def next_step(self, context: ContextBundle) -> AssistantStep: ...


def retryable_status(status: int | None) -> bool:
    return status is None or status in (408, 409, 429) or status >= 500


# -- token estimate ----------------------------------------------------------


def estimate_tokens(messages: Sequence[dict[str, Any]], tools: Iterable[ToolSpec] = ()) -> int:
    """Rough input size for budget reservations: about 3 characters per token.

    Errs high for English and is close for Chinese; real usage replaces it
    when the call is settled.
    """
    return measure(messages, tools).est_tokens


# -- tool names ----------------------------------------------------------------

_WIRE_NAME = re.compile(r"[^A-Za-z0-9_-]")


def wire_name(name: str) -> str:
    """Tool name as providers accept it (``^[A-Za-z0-9_-]{1,64}$``).

    ``files.read`` becomes ``files_read``. Deterministic, so a name in the
    history converts the same way on every call.
    """
    return _WIRE_NAME.sub("_", name)[:64]


class ToolNames:
    """Maps harness tool names to wire names and back for one request."""

    def __init__(self, tools: Iterable[ToolSpec], history: Iterable[str] = ()) -> None:
        self._to_wire: dict[str, str] = {}
        self._from_wire: dict[str, str] = {}
        for name in [t.name for t in tools] + list(history):
            self.add(name)

    def add(self, name: str) -> str:
        if name in self._to_wire:
            return self._to_wire[name]
        wire = wire_name(name)
        other = self._from_wire.get(wire)
        if other is not None and other != name:
            raise ValueError(f"tool names {other!r} and {name!r} map to the same wire name {wire!r}")
        self._to_wire[name] = wire
        self._from_wire[wire] = name
        return wire

    def to_wire(self, name: str) -> str:
        return self.add(name)

    def from_wire(self, wire: str) -> str:
        return self._from_wire.get(wire, wire)

    def openai_choice(self, context: ContextBundle, config: ModelConfig) -> str | None:
        # OpenAI-compatible relays may not support named choices. History-only
        # names also live in this map, but they are not available this turn.
        choice = context.tool_choice
        if (not choice or config.provider != "openai" or config.base_url != config.preset.base_url
                or "tool_choice" in config.extra_body or "tools" in config.extra_body
                or not any(spec.name == choice for spec in context.tool_specs)):
            return None
        return self.to_wire(choice)


def history_tool_names(messages: Iterable[Message]) -> list[str]:
    return [c.name for m in messages for c in m.tool_calls]


def request_output_cap(config: ModelConfig, requested: int | None, *fields: str, minimum: int = 1) -> int:
    """Check the protocol limit before dispatch, including SDK body overrides."""
    if requested is not None and type(requested) is not int:
        raise ModelError("Invalid output token limit")
    cap = config.max_output_tokens if requested is None else min(config.max_output_tokens, requested)
    if cap < minimum:
        raise ModelError(f"Insufficient output budget for this protocol (minimum {minimum} tokens)")
    # The SDK merges extra_body after explicit arguments. Only check this
    # protocol's output fields, leaving unrelated provider options alone.
    for field in fields:
        if field in config.extra_body:
            value = config.extra_body[field]
            if type(value) is not int or not minimum <= value <= cap:
                raise ModelError("Provider override conflicts with the allowed output token range")
    return cap


def tool_schema(spec: ToolSpec) -> dict[str, Any]:
    schema = dict(spec.input_schema) if spec.input_schema else {}
    schema.setdefault("type", "object")
    if schema["type"] == "object":
        schema.setdefault("properties", {})
    return schema


# -- parsing the answer -------------------------------------------------------


def parse_args(raw: Any) -> tuple[dict[str, Any], str | None, str | None]:
    """(args, problem, raw text). ``problem`` is None when the args are usable."""
    if isinstance(raw, dict):
        return raw, None, None
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}, None, None
    text = raw if isinstance(raw, str) else str(raw)
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        return {}, f"tool arguments are not valid JSON ({exc.msg} at position {exc.pos})", text
    if not isinstance(value, dict):
        return {}, "tool arguments must be a JSON object", text
    return value, None, None


class _SubmitArgs(BaseModel):
    summary: str
    artifacts: dict[str, str] = {}
    evidence: list[str] = []
    time_intent: AnalysisTimeIntent | None = None
    memory_refs: list[str] = Field(default_factory=list, max_length=50)


def _candidate_from_submit(part: ToolCallPart) -> CandidateResult | None:
    if part.invalid:
        return None
    try:
        args = _SubmitArgs.model_validate(part.args)
    except ValidationError:
        return None
    proposal = None
    if "personal_preference" in part.args:
        try:
            proposal = PersonalPreferenceProposal.model_validate(part.args["personal_preference"])
        except ValidationError:
            pass  # Malformed optional metadata must not suppress the user's answer.
    return CandidateResult(
        summary=args.summary,
        artifact_refs=dict(args.artifacts),
        evidence_refs=list(args.evidence),
        time_intent=args.time_intent,
        memory_refs=list(args.memory_refs),
        personal_preference=proposal,
    )


def build_step(
    *,
    model: str,
    protocol: WireProtocol | str,
    text: str,
    calls: list[ToolCallPart],
    usage: Usage | None,
    estimate: Usage | None = None,
    reasoning: str | None = None,
    native: dict[str, Any] | None = None,
    native_ref: str | None = None,
) -> AssistantStep:
    """Turn one parsed answer into an ``AssistantStep``.

    * only ``submit_result`` with valid arguments -> ``candidate_result``;
    * any other tool calls -> ``tool_calls`` (a ``submit_result`` among them
      stays a tool call; the Runner answers it with an error);
    * no tool calls but text -> ``candidate_result`` with the text as summary;
    * nothing at all -> retryable ``ModelError``.
    """
    message = Message(
        role="assistant",
        content=text or "",
        tool_calls=calls,
        reasoning=reasoning or None,
        native=native,
    ).to_dict()
    # A useful answer can have no bill. Standalone estimates are never a receipt.
    charge = usage or estimate or Usage(model_calls=1)
    if calls:
        if len(calls) == 1 and calls[0].name == SUBMIT_RESULT:
            candidate = _candidate_from_submit(calls[0])
            if candidate is not None:
                return AssistantStep(
                    kind=StepKind.CANDIDATE_RESULT,
                    candidate=candidate,
                    usage=charge, usage_unavailable=usage is None,
                    model=model,
                    native_ref=native_ref,
                    message=message,
                )
        return AssistantStep(
            kind=StepKind.TOOL_CALLS,
            tool_calls=[ToolCall(tool=c.name, args=c.args, native_call_id=c.id) for c in calls],
            usage=charge, usage_unavailable=usage is None,
            model=model,
            native_ref=native_ref,
            message=message,
        )
    if text and text.strip():
        return AssistantStep(
            kind=StepKind.CANDIDATE_RESULT,
            candidate=CandidateResult(summary=text.strip()),
            usage=charge, usage_unavailable=usage is None,
            model=model,
            native_ref=native_ref,
            message=message,
        )
    raise ModelError(
        f"{protocol} model {model} returned neither text nor tool calls",
        retryable=True,
        usage=usage,
        usage_missing=usage is None,
    )


def sdk_receipt(response: Any, observation: CallObservation | None) -> Any:
    """Owned SDKs can coerce invalid counts. Use only the bound, raw whitelisted fields."""
    if observation is None:
        return response
    observation.sdk_usage(response)
    if observation.hook_owner is None or not isinstance(response, BaseModel):
        return response  # Injected clients expose just their parsed protocol object.
    native = observation.native_usage
    fields = native.fields if native is not None else {}
    # Preserve the distinction between a nullable cache counter and a malformed one.
    usage = {
        name: f.value if f.reason in (None, "null") else f.reason
        for name, f in fields.items() if f.status != "absent"
    }
    if observation.chat_total is not None:
        usage["total_tokens"] = observation.chat_total
    return response.model_copy(update={"usage": usage})


def reported_usage(protocol: WireProtocol, usage: Any) -> Usage | None:
    """Only complete, strictly typed protocol counters can replace a reservation."""
    def get(name: str, default=None):
        if isinstance(usage, Mapping):
            return usage.get(name, default)
        if isinstance(usage, BaseModel) and name not in usage.model_fields_set:
            return default
        return getattr(usage, name, default)

    if protocol == WireProtocol.OPENAI_CHAT:
        inputs, outputs = get("prompt_tokens"), get("completion_tokens")
    else:
        inputs, outputs = get("input_tokens"), get("output_tokens")
    # OpenAI cache/reasoning details are subsets. Only Anthropic adds cache tokens.
    cache: tuple[Any, ...] = ()
    if protocol == WireProtocol.ANTHROPIC_MESSAGES:
        cache = tuple(n for n in (get("cache_read_input_tokens"), get("cache_creation_input_tokens"))
                      if n is not None)
    if any(type(n) is not int or n < 0 for n in (inputs, outputs, *cache)):
        return None
    if not (inputs or outputs or any(cache)):
        return None  # An all-zero pair cannot substantiate a generated answer.
    return Usage(model_calls=1, input_tokens=inputs + sum(cache), output_tokens=outputs)


def sdk_failure(protocol: WireProtocol, exc: Any) -> ModelError:
    """OpenAI SDKs can unwrap 'error' and drop its sibling usage receipt."""
    status = exc.status_code
    body = getattr(exc, "body", None)
    response = getattr(exc, "response", None)
    if isinstance(response, httpx.Response) and response.is_stream_consumed:
        try:
            if len(response.content) <= 16384:
                payload = response.json()
                if isinstance(payload, Mapping):
                    body = payload
        except (ValueError, RecursionError, httpx.ResponseNotRead):
            pass  # Keep the SDK's parsed body. Never reread an error stream.
    return http_failure(protocol, status, f"model request failed with HTTP {status}", body)


def http_failure(protocol: WireProtocol, status: int, message: str, body: Any = None) -> ModelError:
    """Use a bill when supplied. A server/timeout error is not an explicit rejection."""
    body = body if isinstance(body, Mapping) else {}
    error = body["error"] if isinstance(body.get("error"), Mapping) else body
    receipt = body if "usage" in body else error
    supplied = "usage" in receipt
    usage = reported_usage(protocol, receipt.get("usage")) if supplied else None
    # The evaluation worker stops a batch on an exhausted account. Never copy provider text.
    exhausted = status == 429 and any(
        error.get(key) in ("insufficient_quota", "credit_balance_exhausted") for key in ("code", "type")
    )
    if exhausted:
        message += " (insufficient_quota)"
    refused = 300 <= status < 400 or status in (400, 401, 403, 404, 405, 413, 415, 422, 429)
    return ModelError(message, retryable=retryable_status(status) and not exhausted, status_code=status, responded=True,
                      usage=usage, usage_missing=usage is None and (supplied or not refused))


def drop_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: drop_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [drop_none(v) for v in value]
    return value
