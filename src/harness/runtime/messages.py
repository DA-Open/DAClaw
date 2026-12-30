"""Provider-neutral transcript used in ``ContextBundle.messages``.

The Runner and ContextBuilder only write these shapes; each model adapter
converts them to its wire format and back. Keeping one format means a task
can switch model or provider between attempts without rewriting history.

A message is a plain dict (so it fits ``ContextBundle.messages``), validated
through :class:`Message`:

* ``system`` / ``user``: ``content`` text.
* ``assistant``: optional ``content`` text, ``tool_calls``, the model's
  ``reasoning`` text if it returned any, and ``native``: the provider's own
  output, which the same protocol sends back unchanged (Anthropic thinking
  signatures, Responses reasoning items) so tool-call pairing keeps working.
* ``tool``: the answer to one tool call, by ``tool_call_id``.

Every tool call in an assistant message gets exactly one ``tool`` message
before the next model call; providers reject the request otherwise.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..contracts import ToolSpec

# The model ends its work by calling this tool (or by answering in plain
# text). The adapter turns the call into a ``candidate_result`` step; it never
# reaches ToolGateway.
SUBMIT_RESULT = "submit_result"

SUBMIT_RESULT_SPEC = ToolSpec(
    name=SUBMIT_RESULT,
    description=(
        "Finish the task. Call it alone, after the other tools have finished. "
        "List the artifacts you wrote by name and ID; the result is checked "
        "against the task's acceptance conditions."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "What was done and what the result is."},
            "artifacts": {
                "type": "object",
                "description": 'Artifacts that make up the result, name -> artifact ID, e.g. {"draft": "art_..."}.',
                "additionalProperties": {"type": "string"},
            },
            "evidence": {
                "type": "array",
                "description": "Artifact or action IDs that support the result.",
                "items": {"type": "string"},
            },
        },
        "required": ["summary"],
    },
    read_only=True,
    side_effects=False,
    idempotent=True,
)

# The dialogue runner creates its sole reply artifact from summary.
DIALOGUE_SUBMIT_RESULT_SPEC = SUBMIT_RESULT_SPEC.model_copy(update={
    "description": "Send the final reply to the user. Call this tool alone.",
    "input_schema": SUBMIT_RESULT_SPEC.input_schema | {
        "properties": {
            "summary": {"type": "string", "description": "The complete user-facing reply, delivered verbatim."},
            "evidence": SUBMIT_RESULT_SPEC.input_schema["properties"]["evidence"] | {
                "description": (
                    "Copy only supporting artifact IDs or successful action IDs. For a saved fact, "
                    "use the action ID of the read in this task. Never cite a topic, a search key, "
                    "a title or your own text. Do not claim a saved fact you could not verify."
                )
            },
        },
    },
})

# The wrapper executes a single private action instead of publishing a chat reply.
WORKSPACE_SUBMIT_RESULT_SPEC = DIALOGUE_SUBMIT_RESULT_SPEC.model_copy(update={
    "description": "Return one action to the private workspace. Call this tool alone.",
    "input_schema": DIALOGUE_SUBMIT_RESULT_SPEC.input_schema | {
        "properties": DIALOGUE_SUBMIT_RESULT_SPEC.input_schema["properties"] | {
            "summary": {"type": "string", "description": "One JSON action as a string. Omit plans and commentary."},
            "evidence": DIALOGUE_SUBMIT_RESULT_SPEC.input_schema["properties"]["evidence"] | {
                "description": "Use [] for inline data. Filenames are not evidence IDs."
            },
        },
    },
})

Role = Literal["system", "user", "assistant", "tool"]


class _Msg(BaseModel):
    model_config = ConfigDict(extra="forbid")


CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC = SUBMIT_RESULT_SPEC.model_copy(update={
    "description": "Submit the checked data analysis. Call it alone.",
    "input_schema": SUBMIT_RESULT_SPEC.input_schema | {
        "properties": SUBMIT_RESULT_SPEC.input_schema["properties"] | {
            "summary": {
                "type": "string",
                "description": "Brief status without numbers. The user receives the checked Answer.",
            },
            "artifacts": {
                "type": "object",
                "properties": {
                    "analysis": {"type": "string", "description": "Required Markdown artifact ID."},
                    "chart": {"type": "string", "description": "Chart artifact ID when requested."},
                    "report": {"type": "string", "description": "HTML brief artifact ID when requested."},
                },
                "required": ["analysis"], "additionalProperties": False,
            },
            "evidence": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1},
                         "description": "Use successful data.query query_ref IDs."},
        },
        "required": ["summary", "artifacts", "evidence"],
    },
})


ANALYSIS_SUBMIT_RESULT_SPEC = CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC.model_copy(update={
    "input_schema": CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC.input_schema | {
        "properties": CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC.input_schema["properties"] | {
            "evidence": CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC.input_schema["properties"]["evidence"] | {
                "minItems": 0,
                "description": "Successful current data.query receipt IDs. Use an empty list for a historical-only answer.",
            },
            "time_intent": {"type": "string", "enum": ["historical", "recompute", "compare"],
                            "description": "Whether the answer recalls a past result, computes a current result, or presents both."},
            "memory_refs": {"type": "array", "items": {"type": "string"}, "maxItems": 50,
                            "description": "Versioned memory references actually used for facts or historical evidence."},
        },
        "required": ["summary", "artifacts", "evidence", "time_intent"],
    },
})


class ToolCallPart(_Msg):
    id: str
    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    # Set when the model's arguments were not a JSON object. ``raw_args`` keeps
    # what it sent so the transcript stays faithful.
    invalid: str | None = None
    raw_args: str | None = None


class ImagePart(_Msg):
    media: Literal["image/png", "image/jpeg", "image/webp"]
    data: str


class Message(_Msg):
    images: list[ImagePart] = Field(default_factory=list)
    role: Role
    content: str = ""
    tool_calls: list[ToolCallPart] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None
    is_error: bool = False
    reasoning: str | None = None
    native: dict[str, Any] | None = None
    # What wrote the message when it is not the user or the model, e.g.
    # "budget_reminder". Adapters ignore it.
    kind: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_defaults=True) | {"role": self.role}


def system(text: str) -> dict[str, Any]:
    return Message(role="system", content=text).to_dict()


def user(text: str, kind: str | None = None) -> dict[str, Any]:
    return Message(role="user", content=text, kind=kind).to_dict()


def tool_result(call_id: str, name: str, content: str, *, is_error: bool = False) -> dict[str, Any]:
    return Message(
        role="tool", tool_call_id=call_id, name=name, content=content, is_error=is_error
    ).to_dict()


def parse(messages: list[dict[str, Any]]) -> list[Message]:
    return [Message.model_validate(m) for m in messages]


def native_for(message: Message, protocol: str) -> dict[str, Any] | None:
    """The provider output stored on ``message`` if it came from ``protocol``."""
    if message.native and message.native.get("protocol") == protocol:
        return message.native
    return None
