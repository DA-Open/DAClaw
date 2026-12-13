"""Owner-authorized view of a single dialogue operation and its read receipts."""

from .contracts import InvalidTransition, NotFound, TaskStatus
from .delivery.service import verified_result
from .dialogue import message_ids
from .dialogue_runs import turn_runs, workflow_runs
from .workspace_waits import WAIT_ENTRY


def enabled(dialogue, actor):
    flags = dialogue.delivery.policy.features.get(actor.scope_id)
    return bool(flags and flags.dialogue_recovery)


def _attempts(turn):
    return {"current_task_id": turn.current_id, "attempt_history_complete": turn.complete,
            "attempts": [{"task_id": task.id, "status": task.status.value, "lease_attempts": task.lease_epoch,
                          "initial": None if turn.initial_id is None else task.id == turn.initial_id}
                         for task in turn.tasks]}


async def _versions(dialogue, actor, entry):
    inputs = []
    body = entry["body"]
    authorized = {(source.get("id"), source.get("logical"), source.get("event")) for source in body.get("sources", ())}
    for pin in body.get("selected", ()):
        source, logical, event = pin.get("id"), pin.get("logical"), pin.get("event")
        used = pin.get("revision")
        current = None
        if source and logical and event and (source, logical, event) in authorized:
            try:
                current = await dialogue.source_version(actor, logical, foreground=True)
            except (NotFound, PermissionError):
                pass
        inputs.append({"source_id": source, "used_revision": used, "version_event": event,
                       "current_revision": current.seq if current else None,
                       "still_current": (used == current.seq and event == current.id)
                       if used is not None and current is not None else None})
    return inputs


async def _result(dialogue, actor, task):
    if task is None or task.status is not TaskStatus.SUCCEEDED:
        return {"verified": None, "published": False, "available": False}
    verified = task.result_ref and await verified_result(dialogue.repos, task, task.result_ref)
    if not verified:
        return {"verified": None, "published": None, "available": None}
    available = task.result_expires_at is None or task.result_expires_at > dialogue.clock()
    if available:
        try:
            artifact = await dialogue.repos.artifacts.get(actor.scope_id, task.result_ref)
            available = await dialogue.delivery.artifact_permitted(artifact)
        except NotFound:
            available = False
    return {"verified": True, "published": True, "available": available}


def _current(turn):
    return next((task for task in turn.tasks if task.id == turn.current_id), None)


async def _workflow_stage(dialogue, actor, conversation, turn, version_reads):
    if turn.entry_id not in version_reads:
        entry = await dialogue.parent(actor, conversation, f"{turn.entry_id}:user")
        version_reads[turn.entry_id] = (entry, await _versions(dialogue, actor, entry))
    entry, inputs = version_reads[turn.entry_id]
    if entry["revision"] != turn.revision or entry["task_id"] != turn.current_id:
        raise InvalidTransition("workflow changed while being read; retry the query")
    return _attempts(turn) | {"inputs": inputs, "output": await _result(dialogue, actor, _current(turn))}


async def _workspace(dialogue, actor, conversation, entry):
    body, task_id = entry["body"], entry["task_id"]
    if body.get("workspace_wait") and not task_id:
        if dialogue.workspace_waits is None:
            raise NotFound("workspace wait is unavailable")
        wait = await dialogue.workspace_waits.recovery_status(actor, conversation["id"], entry["id"])
        return {"kind": "workspace_wait"} | wait
    if snapshot := body.get("workspace_snapshot_id"):
        return {"kind": "workspace_snapshot"} | await dialogue.workspace_pages.read(actor, conversation, snapshot, task_id)
    if evidence := body.get("workspace_evidence_id"):
        row = await dialogue.workspace_evidence.read(actor, conversation, evidence, task_id)
        sources = [{field: part[field] for field in ("path", "file_sha256", "start_line", "end_line")}
                   for part in row["fragments"]]
        result = {"kind": "workspace_evidence", "evidence_id": evidence, "sources": sources}
        if body.get("workspace_wait"):
            result["wait_id"] = entry["id"]
        return result
    return None


async def _fixed_job(dialogue, actor, conversation, entry, task):
    job = entry["body"].get("fixed_job")
    if not job:
        return None
    service = getattr(dialogue, "fixed_jobs", None)
    syncs = getattr(dialogue, "table_syncs", None)
    if service is None or not service.enabled(actor) or syncs is None:
        raise NotFound("device fixed job is unavailable")
    view = await service._view(actor, entry)
    sync = await syncs.recovery_version(actor, conversation, job)
    verified = bool(task and task.result_ref and await verified_result(dialogue.repos, task, task.result_ref))
    return {field: view[field] for field in ("recipe", "revision", "sha256", "published", "output_source_id",
                                            "output_revision")} | {
        "sync": sync, "verified": verified, "available": verified and view["available"],
    }


def _next(status, inputs, output, device):
    if device and device["status"] in {"writing", "unknown"}:
        return "check_device_receipt"
    if status == "waiting_local":
        return "continue_on_bound_device"
    if status in {"revoked", "expired"} or any(item["still_current"] is False for item in inputs):
        return "select_current_inputs"
    if status in {"failed", "cancelled"}:
        return "review_or_restart"
    if status == "succeeded":
        return "open_result" if output["available"] else "review_result_availability"
    return "wait"


async def recovery_view(dialogue, actor, cid, mid, *, device_operation_id=None):
    if not enabled(dialogue, actor):
        raise NotFound("operation recovery is unavailable")
    conversation = await dialogue.store.get("conversations", cid, actor)
    entry = await dialogue.parent(actor, conversation, mid)
    if entry["kind"] not in {"turn", WAIT_ENTRY}:
        raise NotFound("operation recovery is unavailable")
    user_id, reply_id = message_ids(entry)
    async with dialogue.store.transaction() as tx:
        own_conversation = await tx.owned("conversations", cid, actor)
        current = await tx.get("entries", entry["id"])
        if (not current or current["conversation_id"] != cid or current["position"] <= own_conversation["cleared"]
                or current["revision"] != entry["revision"]):
            raise InvalidTransition("operation changed while being read; retry the query")
        history = await turn_runs(tx, actor, current)
    task = _current(history)
    if task:
        await dialogue.check_task(actor, task)
    inputs = await _versions(dialogue, actor, entry)
    version_reads = {entry["id"]: (entry, inputs)}
    workspace = await _workspace(dialogue, actor, conversation, entry)
    fixed = await _fixed_job(dialogue, actor, conversation, entry, task)
    device = None
    if device_operation_id:
        service = getattr(dialogue, "device_exports", None)
        if service is None:
            raise NotFound("device operation is unavailable")
        device = await service.recovery_receipt(actor, cid, reply_id, device_operation_id)
    flow = None
    status = task.status.value if task else (workspace or {}).get("status", "unknown")
    body = entry["body"]
    decision_inputs = inputs
    if flow_id := (history.current_id if body.get("workflow") else body.get("workflow_parent")):
        flow = await workflow_runs(dialogue, actor, cid, flow_id)
        analysis_task = _current(flow.analysis) if flow.analysis else None
        status = analysis_task.status.value if analysis_task else flow.phase
        transform = await _workflow_stage(dialogue, actor, conversation, flow.transform, version_reads)
        analysis = await _workflow_stage(dialogue, actor, conversation, flow.analysis, version_reads) if flow.analysis else None
        decision_inputs = transform["inputs"] + (analysis["inputs"] if analysis else [])
        output = analysis["output"] if analysis else await _result(dialogue, actor, None)
    elif fixed:
        output = {field: fixed[field] for field in ("verified", "published", "available")}
    else:
        output = await _result(dialogue, actor, task)
    latest = await dialogue.store.get("conversations", cid, actor)
    reread = await dialogue.parent(actor, latest, mid)
    if reread["revision"] != history.revision or reread["task_id"] != history.current_id:
        raise InvalidTransition("operation changed while being read; retry the query")
    if task and (await dialogue.tasks.get(actor.scope_id, task.id)).version != task.version:
        raise InvalidTransition("operation changed while being read; retry the query")
    if flow:
        for stage_entry, before in version_reads.values():
            if before != await _versions(dialogue, actor, stage_entry):
                raise InvalidTransition("workflow inputs changed while being read; retry the query")
        if flow != await workflow_runs(dialogue, actor, cid, flow.id):
            raise InvalidTransition("workflow changed while being read; retry the query")
    result = {"message_id": user_id, "reply_id": reply_id, "status": status,
              "next_action": _next(status, decision_inputs, output, device),
              "inputs": inputs, "output": output} | _attempts(history)
    if flow:
        result["workflow"] = {"workflow_id": flow.id, "phase": flow.phase,
                              "previous_message_id": flow.previous_message_id,
                              "transform": transform, "analysis": analysis}
    if workspace:
        result["workspace"] = workspace
    if fixed:
        result["fixed_job"] = fixed
    if device:
        result["device_operation"] = device
    return result
