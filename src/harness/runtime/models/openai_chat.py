"""Chat Completions adapter (``openai_chat``).

Works with OpenAI and the "OpenAI compatible" endpoints of other vendors,
local servers and relays. Vendor differences handled here:

* reasoning text comes back as ``reasoning_content`` (DeepSeek, Kimi, GLM,
  Qwen, vLLM) or ``reasoning`` (OpenRouter, some vLLM builds);
* some vendors require their reasoning field sent back during a tool-call
  loop; ``echo_fields`` lists which (other vendors reject unknown fields);
* Gemini carries thought signatures in ``tool_calls[].extra_content``;
* servers without a ``usage`` block get an estimate, so the budget still
  moves.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import openai

from ...contracts import AssistantStep, ContextBundle, ToolSpec, Usage, new_id
from ..messages import Message, ToolCallPart, native_for, parse
from ..model_measurement import instrument_owned_sdk, observe_sdk
from .base import (
    ModelError,
    ToolNames,
    build_step,
    estimate_tokens,
    history_tool_names,
    sdk_failure,
    parse_args,
    request_output_cap,
    reported_usage,
    sdk_receipt,
    tool_schema,
)
from .config import ModelConfig, WireProtocol

PROTOCOL = WireProtocol.OPENAI_CHAT

# Standard fields of a Chat Completions message; anything else the server
# returns is vendor-specific and kept in ``native``.
_STANDARD_MESSAGE_KEYS = {"role", "content", "tool_calls", "function_call", "refusal", "audio", "annotations"}
_STANDARD_CALL_KEYS = {"id", "type", "function", "index"}


class OpenAIChatAdapter:
    supports_images = True
    protocol = PROTOCOL
    require_billed_json = False
    describe_empty_json = False
    describe_actionless_length = False

    def __init__(
        self,
        config: ModelConfig,
        *,
        client: Any | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.config = config.resolved()
        self.model = self.config.model
        self.max_output_tokens = self.config.max_output_tokens
        self._hook_owner = None
        if client is None:
            client = openai.AsyncOpenAI(
                # Local servers take any key; the SDK refuses an empty one.
                api_key=self.config.api_key(env) or "not-needed",
                base_url=self.config.base_url,
                timeout=self.config.timeout_sec,
                max_retries=self.config.max_retries,
                default_headers=dict(self.config.extra_headers) or None,
            )
            self._hook_owner = instrument_owned_sdk(client)
        self._client = client

    # -- request ----------------------------------------------------------

    def build_request(
        self, context: ContextBundle, *, max_output_tokens: int | None = None
    ) -> dict[str, Any]:
        return self._prepare(context, max_output_tokens)[0]

    def _prepare(
        self, context: ContextBundle, max_output_tokens: int | None
    ) -> tuple[dict[str, Any], ToolNames]:
        cfg = self.config
        messages = parse(context.messages)
        names = ToolNames(context.tool_specs, history_tool_names(messages))
        request: dict[str, Any] = {
            "model": cfg.model,
            "messages": self._messages(messages, names, with_tools=bool(context.tool_specs)),
            cfg.max_tokens_param or "max_tokens": request_output_cap(
                cfg, max_output_tokens, "max_tokens", "max_completion_tokens"
            ),
        }
        if context.tool_specs:
            request["tools"] = [_tool(spec, names) for spec in context.tool_specs]
            if choice := names.openai_choice(context, cfg):
                request["tool_choice"] = {"type": "function", "function": {"name": choice}}
        if cfg.temperature is not None:
            request["temperature"] = cfg.temperature
        if cfg.reasoning_effort:
            request["reasoning_effort"] = cfg.reasoning_effort
        if cfg.extra_body:
            request["extra_body"] = dict(cfg.extra_body)
        return request, names

    def _messages(
        self, messages: list[Message], names: ToolNames, *, with_tools: bool
    ) -> list[dict[str, Any]]:
        echo = set(self.config.echo_fields or ())
        thinking = self.config.extra_body.get("thinking")
        echo_local = (
            with_tools and self.config.provider == "deepseek" and "reasoning_content" in echo
            and not (isinstance(thinking, dict) and thinking.get("type") == "disabled")
        )
        out: list[dict[str, Any]] = []
        for m in messages:
            if m.role in ("system", "user"):
                content = m.content
                if m.images:
                    content = [{"type": "text", "text": m.content}, *[
                        {"type": "image_url", "image_url": {"url": f"data:{i.media};base64,{i.data}"}} for i in m.images]]
                out.append({"role": m.role, "content": content})
            elif m.role == "tool":
                content = f"Error: {m.content}" if m.is_error else m.content
                out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": content})
            else:
                reply = self._assistant(m, names, echo)
                # DeepSeek thinking with tools requires the field on assistant history.
                # Local retrieval and compression never ran inference. Only these
                # messages have a known empty value. Never guess for a provider reply.
                if (echo_local and m.native is None and m.reasoning is None
                        and m.kind in ("scripted_tool_call", "analysis_report_sources", "analysis_revision_excerpt")):
                    reply["reasoning_content"] = ""
                out.append(reply)
        return out

    @staticmethod
    def _assistant(m: Message, names: ToolNames, echo: set[str]) -> dict[str, Any]:
        native = native_for(m, PROTOCOL) or {}
        call_extras = native.get("tool_call_extras", {})
        message: dict[str, Any] = {"role": "assistant", "content": m.content or None}
        calls = []
        for c in m.tool_calls:
            arguments = c.raw_args if c.raw_args is not None else json.dumps(c.args, ensure_ascii=False)
            call: dict[str, Any] = {
                "id": c.id,
                "type": "function",
                "function": {"name": names.to_wire(c.name), "arguments": arguments},
            }
            for key, value in call_extras.get(c.id, {}).items():
                if key in echo:
                    call[key] = value
            calls.append(call)
        if calls:
            message["tool_calls"] = calls
        elif message["content"] is None:
            message["content"] = ""
        for key, value in native.get("fields", {}).items():
            if key in echo:
                message[key] = value
        return message

    # -- call ---------------------------------------------------------------

    async def next_step(
        self, context: ContextBundle, *, max_output_tokens: int | None = None
    ) -> AssistantStep:
        request, names = self._prepare(context, max_output_tokens)
        observation = observe_sdk(self._hook_owner, PROTOCOL)
        try:
            response = await self._client.chat.completions.create(**request)
        except openai.APIStatusError as exc:
            raise sdk_failure(PROTOCOL, exc) from None
        except openai.APIConnectionError as exc:
            # Includes timeouts. The server may have run (and billed) the call.
            raise ModelError(f"model request got no response: {_short(exc)}", retryable=True, responded=False) from exc
        response = sdk_receipt(response, observation)
        return self.parse_response(response, request=request, names=names)

    def parse_response(
        self,
        response: Any,
        *,
        request: dict[str, Any] | None = None,
        names: ToolNames | None = None,
    ) -> AssistantStep:
        usage = reported_usage(PROTOCOL, getattr(response, "usage", None))
        # Opt-in only for a single, metered JSON decision. Never substitute estimates
        # or accept a first choice from an ambiguous or refused response.
        if self.require_billed_json:
            observed = getattr(response, "usage", None)
            cap = (request or {}).get(self.config.max_tokens_param or "max_tokens")
            if (observed is None or type(cap) is not int or type(observed.prompt_tokens) is not int
                    or type(observed.completion_tokens) is not int or observed.prompt_tokens <= 0
                    or not 0 < observed.completion_tokens <= cap
                    or observed.total_tokens != observed.prompt_tokens + observed.completion_tokens):
                raise ModelError("missing or inconsistent JSON usage", responded=True)
            charged = usage
            if (len(getattr(response, "choices", None) or ()) != 1 or request.get("tools")
                    or (request.get("extra_body") or {}).get("response_format") != {"type": "json_object"}):
                raise ModelError("expected one JSON decision", responded=True, usage=charged)
        if not getattr(response, "choices", None):
            raise ModelError("model response has no choices", retryable=True, responded=True,
                             usage=usage, usage_missing=usage is None)
        choice = response.choices[0]
        raw = choice.message.model_dump(mode="json", exclude_none=True)
        if self.require_billed_json and (
                choice.finish_reason not in ("stop", "length")
                or (choice.finish_reason == "length" and observed.completion_tokens != cap)
                or raw.get("role") != "assistant" or not isinstance(raw.get("content", ""), str)
                or set(raw) - {"role", "content", "reasoning_content", "reasoning"}):
            raise ModelError("unsupported JSON response channel", responded=True, usage=charged)
        names = names or ToolNames([])
        calls: list[ToolCallPart] = []
        call_extras: dict[str, dict[str, Any]] = {}
        for tc in raw.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args, problem, raw_args = parse_args(fn.get("arguments"))
            call_id = tc.get("id") or new_id("call")
            calls.append(
                ToolCallPart(
                    id=call_id,
                    name=names.from_wire(fn.get("name") or ""),
                    args=args,
                    invalid=problem,
                    raw_args=raw_args,
                )
            )
            extras = {k: v for k, v in tc.items() if k not in _STANDARD_CALL_KEYS}
            if extras:
                call_extras[call_id] = extras
        fields = {k: v for k, v in raw.items() if k not in _STANDARD_MESSAGE_KEYS}
        reasoning = fields.get("reasoning_content") or fields.get("reasoning")
        native = {
            "protocol": str(PROTOCOL),
            "finish_reason": choice.finish_reason,
            "fields": fields,
            "tool_call_extras": call_extras,
        }
        text = raw.get("content") or ""
        if isinstance(text, list):  # a few servers return content parts
            text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
        # Only the caller owning a reserved recovery turn may use these diagnostics.
        # Require a real receipt. Refusals, tool replies and HTTP failures stay separate.
        if ((self.require_billed_json or self.describe_empty_json or self.describe_actionless_length)
                and request and len(response.choices) == 1 and raw.get("role") == "assistant"
                and set(raw) <= {"role", "content", "reasoning_content", "reasoning", "tool_calls"}
                and not raw.get("tool_calls") and isinstance(raw.get("content", ""), str) and not text.strip()):
            observed = getattr(response, "usage", None)
            if (observed is not None and type(observed.prompt_tokens) is int and observed.prompt_tokens > 0
                    and type(observed.completion_tokens) is int and observed.completion_tokens > 0
                    and observed.total_tokens == observed.prompt_tokens + observed.completion_tokens):
                charged = usage
                limit = request.get(self.config.max_tokens_param or "max_tokens")
                if ((self.require_billed_json or self.describe_actionless_length) and self.config.provider == "deepseek"
                        and choice.finish_reason == "length" and type(limit) is int
                        and observed.completion_tokens == limit):
                    raise ModelError("openai_chat model returned neither text nor tool calls", usage=charged,
                                     responded=True, actionless_length=True)
                if ((self.require_billed_json or self.describe_empty_json) and choice.finish_reason == "stop"
                        and "tool_calls" not in raw
                        and not request.get("tools")
                        and (request.get("extra_body") or {}).get("response_format") == {"type": "json_object"}):
                    raise ModelError("empty JSON completion", usage=charged, responded=True, empty_json_stop=True)
        return build_step(
            model=getattr(response, "model", None) or self.model,
            protocol=PROTOCOL,
            text=text,
            calls=calls,
            usage=usage,
            estimate=self._estimate(request, text, calls) if usage is None else None,
            reasoning=reasoning if isinstance(reasoning, str) else None,
            native=native,
            native_ref=getattr(response, "id", None),
        )

    @staticmethod
    def _estimate(request: dict[str, Any] | None, text: str, calls: list[ToolCallPart]) -> Usage:
        input_tokens = estimate_tokens(request["messages"]) if request else 0
        output_chars = len(text) + sum(len(json.dumps(c.args, ensure_ascii=False)) for c in calls)
        return Usage(model_calls=1, input_tokens=input_tokens, output_tokens=output_chars // 3 + 1)


def _tool(spec: ToolSpec, names: ToolNames) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": names.to_wire(spec.name),
            "description": spec.description,
            "parameters": tool_schema(spec),
        },
    }


def _short(exc: Exception, limit: int = 300) -> str:
    text = str(exc)
    return text if len(text) <= limit else text[:limit] + "..."
