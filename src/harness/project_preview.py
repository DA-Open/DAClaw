"""Read a bounded, versioned project sample using the ordinary audited parser tools."""
import csv
from io import StringIO
import json

from .collection_view import validate_view
from .contracts import (
    Acceptance, AgentRole, ArtifactInput, CandidateResult, CheckSpec, ErrorCode, InvalidTransition, NotFound,
    RunLane, TaskError, TaskOrigin, TaskOutcome, TaskRequest, TaskStatus, ToolCall, ToolStatus,
    TriggerType, VerificationStatus,
)
from .dialogue import digest
from .tools.connectors.data import _quoted

CAPABILITY = "table_preview@1"


async def attachment_pin(dialogue, actor, cid, aid):
    from . import dialogue_attachments as uploads

    conv = await dialogue.store.get("conversations", cid, actor)
    row = await uploads.visible(dialogue, actor, conv, aid)
    if row["media"] != "table":
        raise NotFound("the attachment is not a table")
    event = await dialogue.source_version(actor, row["logical"], foreground=True)
    if event.id != row["event"]:
        raise NotFound("attachment source version is unavailable")
    return uploads.pin(row)


async def message_pin(dialogue, actor, cid, mid, sid):
    conv = await dialogue.store.get("conversations", cid, actor)
    row = await dialogue.parent(actor, conv, mid)
    if row["kind"] == "turn" and mid == row["id"] + ":user":
        for pin in row["body"]["selected"]:
            if pin["id"] == sid:
                return conv, pin
    raise NotFound("message input is unavailable")


async def start_preview(system, actor, pid, sid, request_key=None, *, cid=None, mid=None, ranking=None):
    dialogue = system.dialogue
    subject = sid
    if mid:
        conv, pin = await message_pin(dialogue, actor, cid, mid, sid)
        pid = conv["project_id"]
        subject = "message-input:" + mid + ":" + sid
    elif cid is None:
        await dialogue.store.get("projects", pid, actor)
        pin, = await dialogue.source_pins(actor, {"project_id": pid}, [sid])
    else:
        pin = await attachment_pin(dialogue, actor, cid, sid)
    identity = [actor.actor_id, cid, subject, pin["event"], request_key]
    goal = "Preview this exact table version."
    if ranking is not None:
        if pin["revision"] != ranking.expected_revision:
            raise InvalidTransition("数据表已更新，请重新打开预览。")
        direction = "DESC" if ranking.descending else "ASC"
        goal = f"Rank table preview by column {ranking.column} {direction}"
        identity.append(goal)
    request = TaskRequest(request_key="project-preview:" + digest(identity),
                          goal=goal, capability_ref=CAPABILITY, subject_ref=subject,
                          acceptance=Acceptance(required_artifacts=["preview"], checks=[CheckSpec(id="artifact_readable")]),
                          input_refs=["file:" + pin["physical"], "dataset-version:" + pin["event"]],
                          limits=dialogue.tasks._config.default_limits, conversation_id=cid)
    origin = TaskOrigin(agent_role=AgentRole.MAIN, agent_profile_ref="main@1", run_lane=RunLane.FOREGROUND,
                        trigger_type=TriggerType.USER)
    planned = await dialogue.tasks.prepare_for_storage(request, actor, origin)
    # The store locks the original binding or the private attachment during admission.
    lock_cid = None if mid and not sid.startswith("att_") else cid
    task = await dialogue.store.create_preview(actor, pid, lock_cid, sid, planned)
    return {"task_id": task.id, "status": task.status, "version_event": pin["event"],
            "source_id": sid, "revision": pin["revision"], "result_ref": task.result_ref}


async def check_preview(dialogue, actor, task):
    if actor.actor_id != task.actor_id or actor.scope_id != task.scope_id:
        raise NotFound("preview is unavailable")
    if task.subject_ref and task.subject_ref.startswith("message-input:") and task.conversation_id:
        mid, _, sid = task.subject_ref.removeprefix("message-input:").rpartition(":")
        _, pin = await message_pin(dialogue, actor, task.conversation_id, mid, sid)
        if task.input_refs != ["file:" + pin["physical"], "dataset-version:" + pin["event"]]:
            raise NotFound("message input version is unavailable")
        return await dialogue.repos.subscriptions.event(actor.scope_id, pin["event"])
    if task.subject_ref and task.subject_ref.startswith("att_") and task.conversation_id:
        pin = await attachment_pin(dialogue, actor, task.conversation_id, task.subject_ref)
        path = pin["logical"]
    else:
        binding = await dialogue.store.lookup("sources", task.subject_ref)
        if not binding or not binding["active"]:
            raise NotFound("preview source is unavailable")
        await dialogue.store.get("projects", binding["project_id"], actor)
        path = binding["path"]
    event = await dialogue.source_version(actor, path, foreground=True)
    if (task.input_refs != ["file:" + event.payload["version_path"], "dataset-version:" + event.id]
            or await dialogue.foreground_transform_status(actor, path)):
        raise NotFound("preview version is unavailable")
    return event


async def execute_preview(dialogue, gateway, verifier, task, execution):
    actor = execution.actor
    event = await check_preview(dialogue, actor, task)
    connected = await gateway.invoke(execution, ToolCall(tool="data.connect", logical_key="preview-connect:" + execution.lease.attempt_id,
        args={"path": event.payload["version_path"], "name": "preview_input"}))
    if connected.status != ToolStatus.SUCCEEDED:
        return TaskOutcome(status=TaskStatus.FAILED, error=connected.error)
    action = next(row for row in await dialogue.repos.actions.list_for_task(task.id) if row.id == connected.action_id)
    stored = await dialogue.delivery.artifacts.read(action.result_ref, actor)
    meta = json.loads(stored.content)["data"]
    columns = meta["columns"][:8]
    names = [_quoted(c["name"]) for c in columns]
    # CSV uses the same spelling for NULL and the empty string; tag non-null cells.
    selection = ", ".join(f"'v' || left(cast({name} as varchar), 64) as {name}" for name in names)
    order = ""
    if task.goal.startswith("Rank table preview by column "):
        import re

        match = re.fullmatch(r"Rank table preview by column ([0-7]) (ASC|DESC)", task.goal)
        if not match or int(match[1]) >= len(columns):
            raise NotFound("preview column unavailable")
        fields = [column["name"] for column in columns]
        view = validate_view({"table": meta["table"], "fields": fields, "order_by": fields[int(match[1])],
                              "descending": match[2] == "DESC", "limit": 3}, [meta["table"]], fields,
                             max_fields=8, max_rows=3)
        # Rank the full source by typed values before truncating any preview cells.
        direction = "DESC" if view["descending"] else "ASC"
        order = f" ORDER BY src.{_quoted(view['order_by'])} {direction} NULLS LAST"
    table = _quoted(meta["table"]) + (" AS src" + order if order else "")
    query = await gateway.invoke(execution, ToolCall(tool="data.query", logical_key="preview-rows:" + execution.lease.attempt_id,
        args={"sql": f"SELECT {selection} FROM {table} LIMIT 3"}))
    if query.status != ToolStatus.SUCCEEDED:
        return TaskOutcome(status=TaskStatus.FAILED, error=query.error)
    document = await dialogue.delivery.artifacts.read(query.artifact_refs[1], actor)
    rows = list(csv.reader(StringIO(document.content.decode(), newline="")))
    await check_preview(dialogue, actor, task)
    sample = {"source_id": task.subject_ref.rsplit(":", 1)[-1], "version_event": event.id, "revision": event.seq,
              "columns": columns, "column_count": len(meta["columns"]), "table": meta["table"],
              "row_count": meta["row_count"], "rows": [[cell[1:] if cell else None for cell in row] for row in rows[1:]]}
    artifact = await dialogue.delivery.artifacts.put(ArtifactInput(
        scope_id=task.scope_id, task_id=task.id, name="table-preview.json", media_type="application/json",
        source_refs=query.artifact_refs, content=json.dumps(sample, ensure_ascii=False).encode()))
    verdict = await verifier.verify(CandidateResult(summary="Table preview.", artifact_refs={"preview": artifact.id}), task)
    if verdict.status != VerificationStatus.PASSED:
        return TaskOutcome(status=TaskStatus.FAILED, verification_ref=verdict.id,
                           error=TaskError(code=ErrorCode.VERIFICATION_FAILED, message="preview failed verification"))
    return TaskOutcome(status=TaskStatus.SUCCEEDED, verification_ref=verdict.id, result_ref=artifact.id,
                       artifact_refs=[artifact.id])
