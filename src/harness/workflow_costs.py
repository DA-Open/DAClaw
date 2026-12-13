"""Read-only, owner-authorized diagnostic for one foreground DE/DA workflow."""

from collections import Counter, defaultdict
from hashlib import sha256

from pydantic import ValidationError

from .contracts import EventType, InvalidTransition, ModelCallMeasurement, ModelCallRecord, TaskStatus, Usage
from .dialogue_runs import workflow_runs


_EVENT_PAGE = 200
_MAX_EVENT_PAGES = 20


async def _calls(events, task):
    context, model_events, conflicts = set(), {}, set()
    malformed = duplicates = after = 0
    complete = False
    for _ in range(_MAX_EVENT_PAGES):
        rows = await events.list(task.scope_id, task_id=task.id, after_seq=after, limit=_EVENT_PAGE)
        for event in rows:
            key = event.payload.get("call_id")
            if event.type is EventType.CONTEXT_BUILT and isinstance(key, str) and key:
                context.add(key)
            if event.type is not EventType.MODEL_CALL:
                continue
            if not isinstance(key, str) or not key:
                malformed += 1
                continue
            record = (event.attempt_id, event.payload)
            if key in model_events:
                duplicates += 1
                if model_events[key] != record:
                    conflicts.add(key)
            else:
                model_events[key] = record
        if rows:
            after = rows[-1].seq
        if len(rows) < _EVENT_PAGE:
            complete = True
            break
    return context, model_events, conflicts, malformed, duplicates, complete, after


def _record(payload):
    # Failed MODEL_CALL events add an error string to the compatibility record.
    # It is neither validated nor returned by this reporting path.
    try:
        return ModelCallRecord.model_validate({k: v for k, v in payload.items() if k != "error"})
    except ValidationError:
        # Preserve a genuine legacy call when its optional extension is unreadable.
        try:
            return ModelCallRecord.model_validate({k: v for k, v in payload.items() if k not in {"error", "measurement"}})
        except ValidationError:
            return None


def _coverage(reported, values):
    return {"reported": len(values), "eligible": reported, "sum_reported": sum(values) if values else None}


def _group(calls):
    native = defaultdict(list)
    states = defaultdict(Counter)
    http_counts, estimates = [], []
    sources = Counter()
    wire_outcomes = Counter()
    for measurement in calls:
        if not isinstance(measurement, ModelCallMeasurement):
            continue
        sources[measurement.budget.source] += 1
        wire_outcomes[measurement.logical.outcome] += 1
        estimates.append(measurement.estimate.context_input_tokens + measurement.estimate.image_input_allowance)
        transport = measurement.transport
        if transport != "unknown" and transport.dispatch_count_lower_bound is not None:
            http_counts.append(transport.dispatch_count_lower_bound)
        for name, field in measurement.native_usage.fields.items():
            states[name][field.status] += 1
            if field.status == "reported":
                native[name].append(field.value)
    return {
        "visible_calls": len(calls), "measured_calls": len(estimates),
        "estimated_input_tokens": _coverage(len(calls), estimates),
        "http_dispatch_lower_bound": _coverage(len(calls), http_counts),
        "native_fields": {name: _coverage(len(calls), native[name]) | {
            "absent": states[name]["absent"], "invalid": states[name]["invalid"],
            "unknown": len(calls) - sum(states[name].values()),
        } for name in sorted(states)},
        "budget_sources": dict(sources), "logical_outcomes": dict(wire_outcomes),
    }


async def workflow_cost_report(dialogue, actor, conversation_id, workflow_id):
    """Resolve the operation's real task links, then recheck access and consistency."""
    before = await workflow_runs(dialogue, actor, conversation_id, workflow_id)
    tasks = []
    total = Usage()
    groups = defaultdict(list)
    history_complete = before.transform.complete and (before.analysis is None or before.analysis.complete)
    scan_complete = integrity_complete = all_terminal = True
    visible = measured = succeeded = missing_evidence = 0
    cursors = {}
    turns = [("transform", before.transform)]
    if before.analysis is not None:
        turns.append(("analysis", before.analysis))
    for stage, turn in turns:
        for task in turn.tasks:
            context, records, conflicts, malformed, duplicate_count, scanned, cursor = await _calls(
                dialogue.repos.events, task,
            )
            if scanned:
                cursors[task.id] = cursor
            total += task.usage
            succeeded += task.status is TaskStatus.SUCCEEDED
            all_terminal = all_terminal and task.status.terminal
            visible += len(records)
            missing = max(len(context - records.keys()), task.usage.model_calls - len(records), 0)
            missing_evidence += missing
            scan_complete = scan_complete and scanned
            integrity_complete = integrity_complete and not conflicts and not malformed
            calls = []
            for key, (attempt, payload) in records.items():
                record = _record(payload) if key not in conflicts else None
                if record is None:
                    integrity_complete = False
                    continue
                measurement = record.measurement
                is_measured = isinstance(measurement, ModelCallMeasurement)
                protocol = measurement.native_usage.protocol if is_measured else None
                # Group by a stable digest without emitting arbitrary provider labels.
                model_id = sha256(record.model.encode()).hexdigest()[:24]
                groups[(protocol or "unknown", model_id)].append(measurement)
                measured += is_measured
                calls.append({"call_id": key, "attempt_id": attempt, "model_id": model_id,
                              "protocol": protocol or "unknown", "measured": is_measured})
            tasks.append({"task_id": task.id, "stage": stage, "current": task.id == turn.current_id,
                          "initial": None if turn.initial_id is None else task.id == turn.initial_id,
                          "status": task.status.value, "lease_attempts": task.lease_epoch,
                          "budget_settled": task.usage.model_dump(), "calls": calls,
                          "recorded_contexts": len(context), "visible_model_call_events": len(records),
                          "missing_model_call_events_lower_bound": missing, "events_complete": scanned,
                          "duplicate_events": duplicate_count, "conflicting_call_ids": len(conflicts),
                          "unidentified_call_events": malformed})
    for task_id, cursor in cursors.items():
        if await dialogue.repos.events.list(actor.scope_id, task_id=task_id, after_seq=cursor, limit=1):
            raise InvalidTransition("workflow events changed while being read; retry the query")
    if before != await workflow_runs(dialogue, actor, conversation_id, workflow_id):
        raise InvalidTransition("workflow changed while being read; retry the query")
    delivered = int(before.analysis is not None and before.phase == TaskStatus.SUCCEEDED)
    ratio_ready = history_complete and all_terminal
    grouped = [{"protocol": key[0], "model_id": key[1]} | _group(calls) for key, calls in sorted(groups.items())]
    known_http = [group["http_dispatch_lower_bound"] for group in grouped]
    known_http_total = sum(item["reported"] for item in known_http)
    return {
        "workflow_id": before.id, "phase": before.phase, "previous_message_id": before.previous_message_id,
        "tasks": tasks, "linked_history_complete": history_complete, "event_scan_complete": scan_complete,
        "model_event_integrity_complete": integrity_complete,
        "settled_task_budget": total.model_dump(), "succeeded_tasks": succeeded, "delivered_workflows": delivered,
        "settled_tokens_per_succeeded_task": total.total_tokens / succeeded if succeeded and ratio_ready else None,
        "settled_tokens_per_delivered_workflow": total.total_tokens if delivered and ratio_ready else None,
        "visible_model_call_events": visible, "measured_calls": measured,
        "missing_model_call_events_lower_bound": missing_evidence,
        "http_dispatch_lower_bound": {"reported": known_http_total, "eligible": visible,
            "sum_reported": sum(item["sum_reported"] for item in known_http if item["reported"]) if known_http_total else None},
        "groups": grouped,
        "measurement_scope": "runner_next_step",
        "outside_coverage": ["direct_adapter_calls", "model_connectivity_checks", "provider_billing"],
    }
