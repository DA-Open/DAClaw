"""Main reads a background result and reserves a mention in separate calls."""
from ...contracts import Actor, ToolResult, ToolSpec, ToolStatus, canonical_json
from .files import _Base


class BackgroundResultsConnector(_Base):
    spec = ToolSpec(name="background_results.read", description=(
        "Read a background result by inbox ID. This does not reserve a notice or mark the result as mentioned. "
        "Set explicit=true only when the user directly asks for this result; that permits old results, marked with their version and expiry."),
        input_schema={"type": "object", "properties": {"id": {"type": "string"}, "explicit": {"type": "boolean"}},
                      "required": ["id"], "additionalProperties": False}, read_only=True, side_effects=False, idempotent=True)

    def __init__(self, delivery, suggestions=None, tasks=None):
        self.delivery = delivery
        self.suggestions = suggestions
        # A suggestion belongs to the user who asked the question, so reading
        # one needs the actor of the task that issued the call.
        self.tasks = tasks

    async def execute(self, call):
        if not str(call.args["id"]).startswith("sug_"):
            data = await self.delivery.read(call.scope_id, call.args["id"], explicit=call.args.get("explicit", False))
        else:
            task = await self.tasks.get(call.scope_id, call.task_id)
            data = await self.suggestions.read(call.scope_id, call.args["id"], actor=Actor(
                scope_id=call.scope_id, actor_id=task.actor_id))
        return ToolResult(status=ToolStatus.SUCCEEDED, summary=canonical_json(data), data=data)


class BackgroundResultsMentionConnector(_Base):
    spec = ToolSpec(
        name="background_results.mention",
        description="Reserve a background result by inbox ID just before mentioning it. Mention it only if reserved.",
        input_schema={"type": "object", "properties": {"id": {"type": "string"}},
                      "required": ["id"], "additionalProperties": False},
        read_only=True, side_effects=False, idempotent=True,
    )

    def __init__(self, delivery, suggestions=None, tasks=None):
        self.delivery = delivery
        self.suggestions = suggestions
        self.tasks = tasks

    async def execute(self, call):
        if not str(call.args["id"]).startswith("sug_"):
            data = await self.delivery.mention(call.scope_id, call.args["id"])
        else:
            task = await self.tasks.get(call.scope_id, call.task_id)
            data = await self.suggestions.mention(call.scope_id, call.args["id"], actor=Actor(
                scope_id=call.scope_id, actor_id=task.actor_id))
        return ToolResult(status=ToolStatus.SUCCEEDED, summary=canonical_json(data), data=data)
