"""Size of each part of a model input (the "context bill" for the harness).

The Runner records one ``context_built`` event per model call with these
sizes, so "why did this call cost so much" can be answered from events alone,
without loading the stored input. Sections follow the order ContextBuilder
uses (spec 6.1) plus what the loop adds afterwards.

Counts use the same estimate as the budget reservation (about 3 characters
per token), so the sections add up to the reserved input size. Real usage per
call is in the ``model_call`` event.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from ..contracts import ContextSection, ContextSizes, ToolSpec, canonical_json

# Section names, in the order they appear in the input.
SYSTEM = "system"  # profile instructions + harness rules
TASK_BRIEF = "task_brief"  # goal, acceptance, inputs, progress, artifacts
HISTORY = "history"  # model turns: text and tool calls
TOOL_RESULTS = "tool_results"
BUDGET_REMINDERS = "budget_reminders"
INJECTED = "injected"  # background-result pointers (P2), user messages added later
TOOL_SPECS = "tool_specs"

ORDER = (SYSTEM, TASK_BRIEF, HISTORY, TOOL_RESULTS, BUDGET_REMINDERS, INJECTED, TOOL_SPECS)


def _tokens(chars: int) -> int:
    return chars // 3


def message_chars(message: dict[str, Any]) -> int:
    # These adapters replay the native assistant output or regenerate it from the
    # normalized transcript after a protocol change. They never send both.
    native = message.get("native")
    # Chat stores the same reasoning both on Message and in fields for
    # provider replay. Only the native field can go on the chat wire.
    if (message.get("role") == "assistant" and isinstance(native, dict)
            and native.get("protocol") == "openai_chat" and isinstance(native.get("fields"), dict)):
        reasoning = message.get("reasoning")
        if isinstance(reasoning, str) and reasoning and any(
            native["fields"].get(key) == reasoning for key in ("reasoning_content", "reasoning")
        ):
            return len(canonical_json({key: value for key, value in message.items() if key != "reasoning"}))
    if isinstance(native, dict) and (
        (native.get("protocol") == "openai_responses" and native.get("output"))
        or (native.get("protocol") == "anthropic_messages" and native.get("content"))
    ):
        normalized = {key: value for key, value in message.items() if key not in {"native", "reasoning"}}
        return max(len(canonical_json(normalized)), len(canonical_json(native)))
    return len(canonical_json(message))


def tool_chars(tools: Iterable[ToolSpec]) -> int:
    return sum(len(canonical_json(tool.model_dump(mode="json"))) for tool in tools)


def total_chars(content: int, message_count: int) -> int:
    # The enclosing JSON array contributes two brackets and a comma per gap.
    return content + 2 + max(0, message_count - 1)


def input_tokens(content: int, message_count: int) -> int:
    return _tokens(total_chars(content, message_count)) + 1


def analysis_costs(
    messages: Sequence[dict[str, Any]], tools: Iterable[ToolSpec], submission: ToolSpec,
    min_output: int, notice: dict[str, Any] | None = None,
) -> tuple[int, int]:
    """Estimate submission and tool turns from a single pass over the same history."""
    common = sum(map(message_chars, messages)) + tool_chars([submission])
    submit = input_tokens(common + (message_chars(notice) if notice is not None else 0),
                          len(messages) + int(notice is not None))
    full = input_tokens(common + tool_chars(tools), len(messages))
    return submit + min_output, full + min_output


def _section_of(index: int, message: dict[str, Any], brief_index: int | None) -> str:
    role = message.get("role")
    kind = message.get("kind")
    if role == "system":
        return SYSTEM
    if role == "tool":
        return TOOL_RESULTS
    if role == "assistant":
        return HISTORY
    if kind == "budget_reminder":
        return BUDGET_REMINDERS
    if index == brief_index:
        return TASK_BRIEF
    return INJECTED


def measure(messages: Sequence[dict[str, Any]], tools: Iterable[ToolSpec] = ()) -> ContextSizes:
    """Split one model input into sections and size each one."""
    brief_index = next(
        (i for i, m in enumerate(messages) if m.get("role") == "user"
         and (not m.get("kind") or m["kind"].startswith("selected_inputs_"))),
        None,
    )
    chars: dict[str, int] = {}
    counts: dict[str, int] = {}
    for i, message in enumerate(messages):
        name = _section_of(i, message, brief_index)
        chars[name] = chars.get(name, 0) + message_chars(message)
        counts[name] = counts.get(name, 0) + 1
    tool_list = list(tools)
    if tool_list:
        chars[TOOL_SPECS] = tool_chars(tool_list)
        counts[TOOL_SPECS] = len(tool_list)

    sections = [
        ContextSection(name=name, items=counts[name], chars=chars[name], est_tokens=_tokens(chars[name]))
        for name in ORDER
        if name in chars
    ]
    size = total_chars(sum(chars.values()), len(messages))
    return ContextSizes(sections=sections, total_chars=size, est_tokens=_tokens(size) + 1)
