"""Restore durable tool progress while rebuilding current permissions."""

import json
import re

from pydantic import BaseModel, ValidationError

from ..contracts import Actor, AgentProfile, AttemptLease, Checkpoint, ContextBundle, HarnessError, NotFound, Task
from ..interfaces import ArtifactStore, ContextBuilder
from ..personal.memory_lookup import ANALYSIS_V5, MAIN_MEMORY_TOOLS, MainMemoryLookup
from ..personal.transform_types import TRANSFORM_CAPABILITY
from ..runtime import messages as msg


DISPLAY_PREFERENCES_BRIEF = "main_display_preferences"
DISPLAY_PREFERENCES_HEADER = "\n\n## 展示偏好（只影响呈现，不影响口径和计算；用户当次明确要求优先）\n"


class CheckpointUnreadable(HarnessError):
    """A checkpoint cannot be restored; starting over would risk repeating work."""


class _SavedCheckpoint(BaseModel):
    checkpoint: Checkpoint
    messages: list[msg.Message]


class ResumingContextBuilder:
    def __init__(self, builder: ContextBuilder, artifacts: ArtifactStore, *,
                 main_memories: MainMemoryLookup | None = None) -> None:
        self._builder = builder
        self._artifacts = artifacts
        self._main_memories = main_memories

    async def build(self, task: Task, profile: AgentProfile, lease: AttemptLease) -> ContextBundle:
        context = await self._builder.build(task, profile, lease)
        if task.checkpoint_ref is None:
            return context
        try:
            artifact = await self._artifacts.read(
                task.checkpoint_ref, Actor(scope_id=task.scope_id, actor_id=task.actor_id)
            )
            saved = _SavedCheckpoint.model_validate_json(artifact.content)
        except (NotFound, ValidationError) as exc:
            raise CheckpointUnreadable(f"checkpoint {task.checkpoint_ref}: {exc}") from exc
        messages = context.messages[:1] + [message.to_dict() for message in saved.messages[1:]]
        if len(messages) > 1 and len(context.messages) > 1:
            replayed, fresh = messages[1], context.messages[1]
            had_preferences = replayed.get("name") == DISPLAY_PREFERENCES_BRIEF
            has_preferences = fresh.get("name") == DISPLAY_PREFERENCES_BRIEF
            if had_preferences or has_preferences:
                content = replayed["content"]
                if had_preferences:
                    content = content.rsplit(DISPLAY_PREFERENCES_HEADER, 1)[0]
                messages[1] = msg.user(content)
                if has_preferences:
                    _, header, section = fresh["content"].rpartition(DISPLAY_PREFERENCES_HEADER)
                    messages[1]["content"] += header + section
                    messages[1]["name"] = DISPLAY_PREFERENCES_BRIEF
        if not saved.checkpoint.pending_calls and task.input_refs:
            # Match complete references in briefs and user prose. Prefer the full
            # name when two paths share a prefix, including a prefix ending in a space.
            refs = sorted(set(task.input_refs), key=len, reverse=True)
            literals = [re.escape(ref) or r"(?<=^- )$" for ref in refs]
            pattern = re.compile(r"(?<!\S)(?:" + "|".join(literals) + r")(?!\S)", re.MULTILINE)
            shown = {
                match.group() for message in saved.messages[1:] if message.role == "user"
                for match in pattern.finditer(message.content)
            }
            new_refs = [ref for ref in task.input_refs if ref not in shown]
            if new_refs:
                messages.append(msg.user("Additional inputs provided on resume:\n" + "\n".join(f"- {r}" for r in new_refs)))
        checkpoint = saved.checkpoint
        if task.capability_ref == TRANSFORM_CAPABILITY:
            messages[0] = messages[0] | {
                "content": messages[0]["content"] + "\nAn earlier attempt's prepared output cannot be submitted. "
                "Use a transform_manifest from a successful pipeline in this attempt.",
            }
        if self._main_memories and task.capability_ref == ANALYSIS_V5:
            messages, stale = await _refresh_memory_history(self._main_memories, task, messages)
            if stale:
                checkpoint = checkpoint.model_copy(update={"pending_calls": [], "pending_action_ids": []})
        return context.model_copy(update={"messages": messages, "checkpoint": checkpoint})


_HIDDEN_MEMORY = "status: failed\nerror (not_found): memory not found"
_HIDDEN_HISTORY = "status: unavailable\nThis saved receipt is unavailable after a memory permission changed."


async def _refresh_memory_history(lookup: MainMemoryLookup, task: Task, messages: list[dict]):
    """Replace inaccessible memory content before the adapter sees a checkpoint.

    Once a receipt changed, later model-written context could contain a
    quotation. Keep tool-call identities and pair every existing result, but
    withhold the possibly derived payloads.
    """
    calls = {}
    tainted_calls = set()
    stale = False
    for message in messages:
        if message["role"] == "assistant":
            for call in message.get("tool_calls", []):
                calls[call["id"]] = call
                if stale:
                    tainted_calls.add(call["id"])
            if stale:
                message["content"] = ""
                message.pop("native", None)
                message.pop("reasoning", None)
                for call in message.get("tool_calls", []):
                    call.update({"args": {}, "raw_args": None, "invalid": None})
            continue
        if message["role"] != "tool":
            continue
        call_id = message.get("tool_call_id")
        raw = message.get("content", "")
        if call_id in tainted_calls:
            message["content"] = _HIDDEN_MEMORY if message.get("name") in MAIN_MEMORY_TOOLS else _HIDDEN_HISTORY
            message["is_error"] = True
            continue
        name = message.get("name")
        if name not in MAIN_MEMORY_TOOLS or not raw.startswith("status: succeeded\n"):
            continue
        try:
            if name == "memory.read":
                args = calls.get(call_id, {}).get("args", {})
                await lookup.resolve(task, str(args.get("ref", "")))
            else:
                rows = json.loads(raw.split("\n", 2)[1])
                fresh = await lookup.filter_search(task, raw.split("\n", 2)[1])
                if fresh != rows:
                    message["content"] = "status: succeeded\n" + json.dumps(fresh, ensure_ascii=False)
                    stale = True
        except (NotFound, ValueError):
            message["content"] = _HIDDEN_MEMORY
            message["is_error"] = True
            stale = True
    if stale:
        replied = {message.get("tool_call_id") for message in messages if message["role"] == "tool"}
        for message in messages:
            if message["role"] == "assistant":
                message["tool_calls"] = [call for call in message.get("tool_calls", []) if call["id"] in replied]
        messages = [message for message in messages if message["role"] != "assistant"
                    or message.get("content") or message["tool_calls"]]
    return messages, stale
