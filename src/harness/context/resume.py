"""Restore durable tool progress while rebuilding current permissions."""

from hashlib import sha256
import json
import re
from collections.abc import Awaitable, Callable, Sequence, Set
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from ..contracts import (
    Action, ActionStatus, Actor, AgentProfile, AttemptLease, Checkpoint, ContextBundle, HarnessError, NotFound, Task,
    ToolCall, canonical_json,
)
from ..interfaces import ArtifactStore, ContextBuilder
from ..capabilities.analysis import ANALYSIS_V5, MAIN_MEMORY_TOOLS, is_dialogue_analysis
from ..personal.memory_lookup import MainMemoryLookup
from ..personal.transform_types import TRANSFORM_CAPABILITY
from ..runtime import messages as msg
from ..storage.repositories import ActionRepository


DISPLAY_PREFERENCES_BRIEF = "main_display_preferences"
DISPLAY_PREFERENCES_HEADER = "\n\n## 展示偏好（只影响呈现，不影响口径和计算；用户当次明确要求优先）\n"


def selected_input_stamp(task: Task) -> str:
    """Identify the exact ordered inputs represented by a compact dialogue brief."""
    return "selected_inputs_" + sha256(canonical_json([task.id, task.input_refs]).encode()).hexdigest()


class CheckpointUnreadable(HarnessError):
    """A checkpoint cannot be restored; starting over would risk repeating work."""


class _SavedCheckpoint(BaseModel):
    checkpoint: Checkpoint
    messages: list[msg.Message]


@dataclass(frozen=True)
class CheckpointReadGuard:
    actions: ActionRepository
    read_tools: Set[str]
    read_allowed: Callable[[Task, Action], Awaitable[bool]]
    artifact_allowed: Callable[[Task, str], Awaitable[bool]]

    async def check(self, task: Task, checkpoint: Checkpoint, messages: Sequence[msg.Message]) -> None:
        """Authorize durable reads before restoring any part of their transcript."""
        action_ids = set(checkpoint.completed_action_ids) | set(checkpoint.pending_action_ids)
        pending = {call.logical_key: call for call in checkpoint.pending_calls if call.tool in self.read_tools}
        receipts = _read_receipts(messages, self.read_tools)
        if action_ids or pending or receipts:
            actions = await self.actions.list_for_task(task.id)
            selected = {action.id: action for action in actions if action.id in action_ids}
            if selected.keys() != action_ids:
                raise CheckpointUnreadable("checkpoint action records are unavailable")
            for action in actions:
                call = pending.get(action.logical_key)
                if call is not None and call.request_hash() == action.request_hash:
                    # The read may have succeeded after the pre-tool checkpoint
                    # was saved. A different request still conflicts in Gateway.
                    selected[action.id] = action
            verified_calls = set()
            for action in selected.values():
                if action.tool not in self.read_tools or action.status is not ActionStatus.SUCCEEDED:
                    continue
                if not await self.read_allowed(task, action):
                    raise CheckpointUnreadable("checkpoint read source is no longer accessible")
                verified_calls.add(action.request_hash)
            if not receipts <= verified_calls:
                raise CheckpointUnreadable("checkpoint read receipt has no durable action record")

        for ref in dict.fromkeys(checkpoint.artifact_refs):
            if not await self.artifact_allowed(task, ref):
                raise CheckpointUnreadable("checkpoint artifact source is no longer accessible")


def _read_receipts(messages: Sequence[msg.Message], read_tools: Set[str]) -> set[str]:
    """Use the tool-call envelope for coverage, without interpreting receipt text."""
    proposals: dict[str, msg.ToolCallPart] = {}
    receipts = set()
    for message in messages:
        if message.role == "assistant":
            proposals = {call.id: call for call in message.tool_calls}
        elif message.role == "tool" and not message.is_error:
            call = proposals.get(message.tool_call_id or "")
            if message.name not in read_tools and (call is None or call.name not in read_tools):
                continue
            if call is None or message.name not in (None, call.name) or call.invalid is not None:
                raise CheckpointUnreadable("checkpoint read receipt has no matching tool call")
            receipts.add(ToolCall(tool=call.name, args=call.args).request_hash())
    return receipts


class ResumingContextBuilder:
    def __init__(self, builder: ContextBuilder, artifacts: ArtifactStore, *,
                 main_memories: MainMemoryLookup | None = None, read_guard: CheckpointReadGuard | None = None) -> None:
        self._builder = builder
        self._artifacts = artifacts
        self._main_memories = main_memories
        self._read_guard = read_guard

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
        if self._read_guard is not None:
            await self._read_guard.check(task, saved.checkpoint, saved.messages)
        messages = context.messages[:1] + [message.to_dict() for message in saved.messages[1:]]
        if len(messages) > 1 and len(context.messages) > 1:
            replayed, fresh = messages[1], context.messages[1]
            had_preferences = replayed.get("name") == DISPLAY_PREFERENCES_BRIEF
            has_preferences = fresh.get("name") == DISPLAY_PREFERENCES_BRIEF
            if had_preferences or has_preferences:
                content = replayed["content"]
                if had_preferences:
                    prefix, header, section = content.rpartition(DISPLAY_PREFERENCES_HEADER)
                    if is_dialogue_analysis(task):
                        # Older dialogue briefs put the single generated paragraph
                        # before the quoted JSON, frozen selection and review notes.
                        # A heading inside the user's goal is never a boundary.
                        if header and prefix.startswith(f"## Goal\n{task.goal}"):
                            _, separator, extra = section.partition("\n\n")
                            content = prefix + separator + extra
                    elif header:
                        content = prefix
                messages[1] = msg.user(content, kind=replayed.get("kind"))
                if has_preferences:
                    _, header, section = fresh["content"].rpartition(DISPLAY_PREFERENCES_HEADER)
                    messages[1]["content"] += header + section
                    messages[1]["name"] = DISPLAY_PREFERENCES_BRIEF
        represented = (is_dialogue_analysis(task)
                       and len(messages) > 1 and messages[1].get("kind") == selected_input_stamp(task))
        if not saved.checkpoint.pending_calls and task.input_refs and not represented:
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
