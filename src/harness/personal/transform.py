"""Bind, verify and publish sandbox transformations using the ordinary task lifecycle."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import datetime, timedelta

from ..contracts import (
    ActionStatus, Actor, AgentRole, ArtifactInput, CandidateResult, ErrorCode, Event, EventType,
    HarnessError, InvalidRequest, NotFound, ReconcileResult, RunLane, TaskError, TaskOutcome, TaskStatus, ToolOutcome,
    ToolCall, ToolResult, ToolSpec, ToolStatus, VerificationStatus, utcnow,
)
from ..results.checkers import _result, successful_tool_results
from ..tools.connectors.data import file_digest, SQL_TIMEOUT_SECONDS
from ..storage.runtime_controls import execution_pause_keys
from ..tools.local_process import LocalProcessTerminated, LocalTaskCancelled, run_local_module, run_while_active
from ..tools.parse_client import ParserContainerOOM, parser_image, run_parser
from .analysis_types import VERSION_SOURCE
from .transform_types import (
    ENGINE, FIXED_JOB_CAPABILITY, FOREGROUND_TRANSFORMS, ORDER_REFUND_CAPABILITY, PREPARE_SOURCE, RERUN_CAPABILITY,
    TRANSFORM_CAPABILITIES, TRANSFORM_CAPABILITY, TRANSFORM_TOOL,
    TransformArguments, TransformCommit, chain_identity, event_for, failed_event, key, lineage_for,
    normalized_path, version_matches, version_vector,
)

TOOL = ToolSpec(
    name=TRANSFORM_TOOL,
    description=(
        "Run a read-only SQL DAG over registered task datasets and prepare a derived Parquet. "
        "sources maps aliases to files, models gives name, layer (stg/int/fct), SQL and optional named parameters. "
        "For XLSX, worksheets optionally maps source aliases to the exact visible titles listed by data.profile. "
        "Use different aliases for different worksheets from the same authorized file. "
        "For SQLite and DuckDB, database_tables maps aliases to exact original names from data.connect. "
        "Use a separate alias for each table, repeating the file path in sources. "
        "Use source('alias') and ref('model') in SQL. Submit the returned transform_manifest artifact."
    ),
    input_schema=TransformArguments.model_json_schema(),
    read_only=True, side_effects=False, idempotent=True,
)


def _failure(code, message):
    return ToolResult(status=ToolStatus.FAILED, error=TaskError(code=code, message=message[:2500]))


def _file_input(ref):
    return ref.removeprefix("file:").removeprefix("//")


class TransformService:
    spec = TOOL

    def __init__(self, repos, artifacts, versions, *, clock=utcnow, runtime_clock=utcnow):
        self.repos, self.artifacts, self.versions = repos, artifacts, versions
        self.clock, self.runtime_clock = clock, runtime_clock
        self.gateway = self.verifier = None
        self._prepare_write = asyncio.Lock()

    async def freeze_task(self, task):
        if self.versions is None:
            raise InvalidRequest("dataset version storage is unavailable")
        if not 1 <= len(task.input_refs) <= 12:
            raise InvalidRequest("transformation needs one to twelve registered file inputs")
        from ..dialogue_attachments import private_ref_parts
        if not task.request_key.startswith("dialogue:") and any(
            private_ref_parts(self.versions, ref) for ref in [task.subject_ref, *task.input_refs]
        ):
            raise InvalidRequest("use the conversation endpoint for private uploads")
        pinned = {}
        try:
            for ref in task.input_refs:
                event = await self._registered(task.scope_id, _file_input(ref), task.agent_role)
                if event.subject_ref in pinned:
                    raise InvalidRequest("a transformation input must name each dataset once")
                pinned[event.subject_ref] = event
        except PermissionError as exc:
            raise InvalidRequest(str(exc)) from exc
        refs = [f"file:{event.payload['version_path']}" for event in pinned.values()]
        refs.extend(f"dataset-version:{event.id}" for event in pinned.values())
        return task.model_copy(update={"input_refs": refs})

    async def frozen_versions(self, task):
        events = [await self.repos.subscriptions.event(task.scope_id, ref.split(":", 1)[1])
                  for ref in task.input_refs if ref.startswith("dataset-version:")]
        if not events or any(event.source != VERSION_SOURCE for event in events):
            raise InvalidRequest("transformation has no locked source versions")
        for event in events:
            await self._check_source(task.scope_id, event, task.agent_role)
        return {event.subject_ref: event for event in events}

    async def _check_source(self, scope, event, role):
        if not await self.versions.derived_allowed(scope, event, role):
            raise PermissionError("a transformation input is no longer authorized")
        if not self.versions.allowed(scope, Path(event.payload["version_path"]), role):
            raise PermissionError("a transformation input is no longer authorized")

    async def _registered(self, scope, ref, role):
        path = normalized_path(ref)
        event = await self.versions.subscriptions.version_registration(scope, path)
        if event is None:
            event = (await self.versions.subscriptions.current_versions(scope, [path])).get(path)
        if not event:
            raise InvalidRequest("transformation inputs must be registered through dataset versioning")
        await self._check_source(scope, event, role)
        return event

    async def _json(self, scope, actor_id, ref):
        content = await self.artifacts.read(ref, Actor(scope_id=scope, actor_id=actor_id))
        return json.loads(content.content)

    async def rerun_snapshot(self, task):
        from ..tasks.proactive_controller import active
        sub = await self.repos.subscriptions.get(task.scope_id, task.subscription_id)
        if sub.capability_ref != RERUN_CAPABILITY or not active(sub, self.clock()):
            raise PermissionError("transformation subscription is inactive")
        rows = await self.repos.subscriptions.decisions(task.scope_id, sub.id)
        row = next((row for row in rows if row.task_id == task.id), None)
        if row is None or row.decision != "admit":
            raise PermissionError("the transformation has no admitted source vector")
        return sub, row.input_snapshot

    async def _output_directory(self, aliases):
        # A mixed transform inherits the narrowest input visibility. Project
        # catalog/bind resolves this directory back to its owning upload.
        private = {}
        for path in aliases.values():
            parts = self.versions.private_parts(path)
            if parts:
                private[Path(path).parent] = parts[2]
        if len(private) <= 1:
            return next(iter(private), Path(aliases[min(aliases)]).parent)
        conversation_dirs = []
        for directory, aid in private.items():
            upload = await self.repos.dialogue.lookup("attachments", aid)
            if not upload or not upload["ready"]:
                raise PermissionError("private input owner is unavailable")
            if upload["target"] == "conversations":
                conversation_dirs.append(directory)
        return min(conversation_dirs or private)

    async def _foreground_output(self, task, logical):
        if (task.capability_ref not in FOREGROUND_TRANSFORMS or task.agent_role is not AgentRole.MAIN
                or task.run_lane is not RunLane.FOREGROUND or not task.request_key.startswith("dialogue:")):
            return False
        from ..dialogue_attachments import foreground_table

        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        if not await foreground_table(self.versions, self.repos, actor, logical):
            return False
        entry = await self.repos.dialogue.run_entry(task.id)
        if not entry or entry["task_id"] != task.id or entry["conversation_id"] != task.conversation_id:
            raise NotFound("transformation dialogue is unavailable")
        conversation = await self.repos.dialogue.get("conversations", task.conversation_id, actor)
        if entry["position"] <= conversation["cleared"]:
            raise NotFound("transformation dialogue is unavailable")
        dialogue = getattr(self.gateway, "dialogue", None)
        if dialogue is not None:
            await dialogue.task_guard(task)
        return True

    async def _fixed_job(self, task):
        from ..fixed_jobs import enabled, job_live

        if (not enabled(self.versions.policy, task.scope_id) or task.agent_role is not AgentRole.MAIN
                or task.run_lane is not RunLane.FOREGROUND or not task.request_key.startswith("dialogue:")):
            raise NotFound("device fixed jobs are unavailable")
        entry = await self.repos.dialogue.run_entry(task.id)
        if (not entry or entry["task_id"] != task.id or entry["conversation_id"] != task.conversation_id
                or not entry["body"].get("fixed_job")):
            raise NotFound("device job has no authorized original turn")
        job = entry["body"]["fixed_job"]
        pin, = entry["body"]["selected"]
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        async with self.repos.dialogue.transaction() as tx:
            conv = await tx.owned("conversations", task.conversation_id, actor)
            if (entry["position"] <= conv["cleared"]
                    or not await job_live(tx, conv, job, pin["logical"], self.clock())):
                raise NotFound("the device job authorization or input revision changed")
        return job, pin["logical"]

    @staticmethod
    def _fixed_arguments(logical):
        from ..fixed_job_recipe import OUTPUT_MODEL

        # Only the executor's versioned fixed recipe runs for this synthetic plan.
        # The regular W7 tool schema does not accept device-specific controls.
        return TransformArguments.model_validate({
            "sources": {"csv": logical}, "output_model": OUTPUT_MODEL,
            "models": [{"name": OUTPUT_MODEL, "layer": "fct", "sql": "SELECT count(*) FROM source('csv')"}],
        })

    async def plan(self, task, arguments):
        if self.versions is None or task.capability_ref not in TRANSFORM_CAPABILITIES:
            raise PermissionError("transformation is not available for this task")
        spec = TransformArguments.model_validate(arguments)
        job = None
        reconciliation = None
        if task.capability_ref == FIXED_JOB_CAPABILITY:
            job, fixed_source = await self._fixed_job(task)
            if spec != self._fixed_arguments(fixed_source):
                raise PermissionError("only the admitted fixed recipe can use this task")
        if task.capability_ref == ORDER_REFUND_CAPABILITY:
            from ..order_refunds import plan_for

            expected, reconciliation = await plan_for(self, task)
            if spec != expected:
                raise PermissionError("only the confirmed reconciliation recipe can use this task")
        sub = None
        if task.capability_ref == RERUN_CAPABILITY:
            sub, snapshot = await self.rerun_snapshot(task)
            pins = snapshot["input_versions"]
            if set(pins) != set(sub.resources):
                raise PermissionError("the registered transformation source map changed")
            known = {path: await self._registered(task.scope_id, pin["path"], task.agent_role)
                     for path, pin in pins.items()}
        else:
            known = await self.frozen_versions(task)
            pins = version_vector(known)
        aliases = {}
        binding = {}
        for alias, supplied in spec.sources.items():
            path = normalized_path(supplied)
            logical = path if path in pins else next((name for name, pin in pins.items() if pin["path"] == path), None)
            if logical is None:
                raise PermissionError("pipeline sources must match the task's registered inputs")
            aliases[alias] = logical
            binding[alias] = pins[logical]
        spec.check_bindings(binding)
        if set(aliases.values()) != set(pins):
            raise ValueError("the pipeline must name every task input")
        spec = spec.model_copy(update={"sources": aliases})
        pipeline = spec.model_dump(mode="json")
        source_dir = await self._output_directory(aliases)
        stem = (f"{spec.output_model}_{task.id.removeprefix('task_')}"
                if job is not None or reconciliation is not None else spec.output_model)
        logical = str(source_dir / f"derived_{stem}.parquet")
        if Path(logical).exists() or logical in pins:
            raise ValueError("the derived name conflicts with a preconfigured input file")
        foreground = await self._foreground_output(task, logical)
        self.versions._authorize(task.scope_id, Path(logical), foreground=foreground)
        if sub and logical != sub.subject_ref:
            raise PermissionError("registered output differs from the locked pipeline")
        if not sub:
            try:
                await self.repos.subscriptions.get(task.scope_id, chain_identity(task.scope_id, logical))
            except NotFound:
                pass
            else:
                raise ValueError("a registered transformation already owns this derived name")
        current = await self.repos.subscriptions.current_versions(task.scope_id, list(pins))
        if not version_matches(pins, current):
            raise ValueError("transformation source revision was superseded")
        for event in known.values():
            if event.payload.get("lineage") and self.versions.transform_status:
                context = {"foreground_actor": Actor(scope_id=task.scope_id, actor_id=task.actor_id)} if foreground else {}
                if await self.versions.transform_status(task.scope_id, [event.subject_ref], **context):
                    raise ValueError("an upstream derived input is not current")
        decision = [ENGINE, pipeline]
        if job is not None:
            decision.extend((job["recipe"], job["column"]))
        if reconciliation is not None:
            decision = [ENGINE, reconciliation]
        lineage = lineage_for(task.scope_id, logical, key(decision), pins, sub.id if sub else None)
        if sub and lineage != snapshot["lineage"]:
            raise ValueError("registered transformation pipeline, parameters or input binding changed")
        request = {"pipeline": pipeline, "inputs": binding}
        if job is not None:
            request["fixed_job"] = {field: job[field] for field in ("recipe", "column", "result")}
            request["fixed_job"]["pipeline_version"] = lineage["pipeline_version"]
            lineage.update(recipe=job["recipe"], column=job["column"], device_result_sha256=key(job["result"]))
        if reconciliation is not None:
            request["order_refunds"] = reconciliation | {"pipeline_version": lineage["pipeline_version"]}
            lineage["recipe"] = reconciliation["recipe"]
        return request, logical, lineage

    async def authorized_action(self, scope, task_id, attempt_id, action_id):
        task = await self.repos.tasks.get(scope, task_id)
        now = self.runtime_clock()
        if task.current_attempt_id != attempt_id or task.status is not TaskStatus.RUNNING or task.cancel_requested_at:
            raise PermissionError("transformation attempt is no longer running")
        attempt = await self.repos.tasks.get_attempt(scope, attempt_id)
        if attempt.lease_expires_at <= now or (task.deadline and task.deadline <= now):
            raise TimeoutError("transformation attempt has expired")
        action = next((row for row in await self.repos.actions.list_for_task(task.id) if row.id == action_id), None)
        if (action is None or action.tool != TRANSFORM_TOOL or action.status is not ActionStatus.RUNNING
                or action.attempt_id != attempt_id or not action.args_ref):
            raise PermissionError("transformation action is not active")
        permission = self.versions.policy.check_tool(
            TRANSFORM_TOOL, scope_id=scope, role=task.agent_role,
            tool_policy_ref=f"{task.agent_role}_tools@1", capability_ref=task.capability_ref,
        )
        if not permission.allowed:
            raise PermissionError("transformation tool is no longer authorized")
        if (await self.repos.events.pauses()).intersection(execution_pause_keys(task)):
            raise PermissionError("transformation execution is paused")
        return task, await self._json(scope, task.actor_id, action.args_ref)

    async def collect_prepared(self, *, grace_seconds=300):
        async with self._prepare_write:
            before = self.runtime_clock() - timedelta(seconds=grace_seconds)
            return await self.versions.collect_prepared(self.repos.events.prepared_path_in_use, before.timestamp())

    async def accept_output(self, scope, task_id, attempt_id, action_id, result, chunks):
        async with self._prepare_write:
            return await self._accept_output(scope, task_id, attempt_id, action_id, result, chunks)

    async def _accept_output(self, scope, task_id, attempt_id, action_id, result, chunks):
        task, args = await self.authorized_action(scope, task_id, attempt_id, action_id)
        request, logical, lineage = await self.plan(task, args)
        model_names = {model["name"] for model in request["pipeline"]["models"]}
        models = result["models"]
        if (result["pipeline_version"] != lineage["pipeline_version"] or len(models) != len(model_names)
                or {model["name"] for model in models} != model_names
                or any(model["status"] != "ok" for model in models)):
            raise ValueError("prepared output does not match the admitted pipeline")
        path = await self.versions.prepare_output(
            scope, logical, result["sha256"], result["size_bytes"], chunks,
            foreground=await self._foreground_output(task, logical),
        )
        latest, latest_arguments = await self.authorized_action(scope, task_id, attempt_id, action_id)
        await self.plan(latest, latest_arguments)
        now = self.runtime_clock()
        receipt = await self.repos.events.append(Event(
            scope_id=scope, task_id=task_id, attempt_id=attempt_id, source=PREPARE_SOURCE, type=EventType.EXTERNAL,
            subject_ref=logical, source_event_id=action_id, occurred_at=now, received_at=now,
            payload={"logical_path": logical, "lineage": lineage, "output": {"path": str(path), **result},
                     "action_id": action_id, "output_model": request["pipeline"]["output_model"]},
        ))
        if receipt.payload["output"]["sha256"] != result["sha256"]:
            raise ValueError("the same action prepared different bytes")
        return receipt.id

    async def execute(self, call):
        try:
            task, args = await self.authorized_action(call.scope_id, call.task_id, call.attempt_id, call.action_id)
            request, logical, lineage = await self.plan(task, args)
            reply = await run_while_active(self._sandbox(request, call), self.repos, task, self.runtime_clock)
            if "memory_limit" in reply:
                return _failure(ErrorCode.LIMITS_EXCEEDED, reply["memory_limit"])
            if "invalid" in reply:
                code = ErrorCode.VERIFICATION_FAILED if task.capability_ref == FIXED_JOB_CAPABILITY else ErrorCode.INVALID_REQUEST
                return _failure(code, reply["invalid"])
            receipt = await self.repos.subscriptions.event(task.scope_id, reply["receipt"])
            result = receipt.payload
            if result["logical_path"] != logical or result["lineage"] != lineage:
                raise ValueError("the output receipt differs from this run")
            manifest_fields = {"receipt": receipt.id}
            if fixed := request.get("fixed_job"):
                manifest_fields.update(
                    recipe={"id": fixed["recipe"], "column": fixed["column"], "encoding": "UTF-8 (optional BOM)",
                            "delimiter": ",", "header": "unique explicit text names", "empty_kind": "empty",
                            "value_kind": "value", "grouping": "exact text, complete frequencies", "engine": ENGINE},
                    result={"total_rows": fixed["result"]["total_rows"], "group_count": len(fixed["result"]["groups"]),
                            "sha256": lineage["device_result_sha256"]},
                )
            elif reconciliation := request.get("order_refunds"):
                manifest_fields["order_refunds"] = reconciliation
            else:
                pipeline = request["pipeline"]
                manifest_fields.update(pipeline=pipeline, files={
                    "dbt_project.yml": "name: harness_transform\nversion: '1.0'\nmodel-paths: ['models']\n",
                    "models": {f"models/{model['layer']}/{model['name']}.sql": model["sql"] for model in pipeline["models"]},
                })
            manifest = await self.artifacts.put(ArtifactInput(
                scope_id=task.scope_id, task_id=task.id, name="transform_manifest.json", media_type="application/json",
                source_refs=[f"file:{logical}", *(f"file:{p}" for p in lineage["input_versions"])],
                content=json.dumps(result | manifest_fields, ensure_ascii=False).encode(),
            ))
        except TimeoutError:
            return _failure(ErrorCode.DEADLINE_EXCEEDED, "transformation exceeded its execution deadline")
        except ParserContainerOOM as exc:
            return _failure(ErrorCode.PARSER_OOM, str(exc))
        except LocalTaskCancelled:
            return _failure(ErrorCode.CANCELLED, "transformation was cancelled")
        except PermissionError as exc:
            return _failure(ErrorCode.FORBIDDEN, str(exc))
        except LocalProcessTerminated as exc:
            return _failure(ErrorCode.TOOL_ERROR, str(exc))
        except (ValueError, OSError, HarnessError, KeyError) as exc:
            return _failure(ErrorCode.INVALID_REQUEST, str(exc))
        warnings = [f"{model['name']}: {warning}" for model in result["output"]["models"] for warning in model["warnings"]]
        return ToolResult(
            status=ToolStatus.SUCCEEDED, artifact_refs=[manifest.id], data={"manifest": manifest.id, "receipt": receipt.id},
            summary=(f"transform_manifest: {manifest.id}\nDerived dataset: {logical}\n" + "\n".join(warnings))[:4000],
        )

    async def _sandbox(self, request, call):
        if parser_image():
            return await run_parser("transform", request, call, timeout=2 * SQL_TIMEOUT_SECONDS)
        isolate_network = sys.platform == "linux"
        if not isolate_network and os.environ.get("DARAOS_HARNESS_SQL_NETWORK_ISOLATION") == "1":
            raise ValueError("Local SQL network isolation requires Linux. Use Harness Docker Compose or a Linux worker.")
        with TemporaryDirectory(prefix="harness-transform-") as directory:
            output = Path(directory, "result.parquet")
            reply = await run_local_module(
                "harness.tools.transform_executor",
                request | {"output_path": str(output), "isolate_network": isolate_network},
                timeout=SQL_TIMEOUT_SECONDS, prefix="harness-transform-sql-",
            )
            if "result" in reply:
                async def chunks():
                    with output.open("rb") as file:
                        while chunk := await asyncio.to_thread(file.read, 1024 * 1024):
                            yield chunk

                reply["receipt"] = await self.accept_output(call.scope_id, call.task_id, call.attempt_id,
                                                           call.action_id, reply["result"], chunks())
            return reply

    async def reconcile(self, action):
        return ReconcileResult(status="unsupported", detail="temporary transformation prepares have no external side effect")

    async def _verified_receipt(self, task, ref, *, active_attempt=True):
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        actions = await successful_tool_results(
            await self.repos.actions.list_for_task(task.id), self.artifacts, actor, task.id, TRANSFORM_TOOL,
        )
        for action, tool in reversed(actions):
            data = tool.data or {}
            if data.get("manifest") != ref or ref not in tool.artifact_refs:
                continue
            receipt = await self.repos.subscriptions.event(task.scope_id, data["receipt"])
            if (receipt.source == PREPARE_SOURCE and receipt.task_id == task.id and receipt.attempt_id == action.attempt_id
                    and receipt.payload["action_id"] == action.id
                    and (not active_attempt or action.attempt_id == task.current_attempt_id)):
                return receipt
        raise ValueError("submit the transform_manifest returned by a successful pipeline in this attempt")

    async def _recheck(self, task, receipt):
        out = receipt.payload["output"]
        expected = self.versions.output_path(
            task.scope_id, receipt.subject_ref, out["sha256"],
            foreground=await self._foreground_output(task, receipt.subject_ref),
        )
        if (str(expected) != out["path"] or expected.stat().st_size != out["size_bytes"]
                or await asyncio.to_thread(file_digest, expected) != out["sha256"]):
            raise ValueError("prepared output bytes differ from their verified receipt")
        action_id = receipt.payload["action_id"]
        action = next(row for row in await self.repos.actions.list_for_task(task.id) if row.id == action_id)
        _, logical, lineage = await self.plan(task, await self._json(task.scope_id, task.actor_id, action.args_ref))
        if logical != receipt.subject_ref or lineage != receipt.payload["lineage"]:
            raise ValueError("prepared input revisions or pipeline do not match the task")

    async def check(self, spec, ctx):
        try:
            ref = ctx.candidate.artifact_refs.get("transform_manifest")
            receipt = await self._verified_receipt(ctx.task, ref)
            await self._recheck(ctx.task, receipt)
        except (HarnessError, OSError, ValueError, KeyError) as exc:
            return _result(spec.id, VerificationStatus.FAILED, str(exc))
        return _result(spec.id, VerificationStatus.PASSED, "pipeline and bounded Parquet verified", [receipt.id])

    async def commit_mutation(self, task, outcome):
        if outcome.status is TaskStatus.SUCCEEDED:
            receipt = await self._verified_receipt(task, outcome.result_ref)
            try:
                await self._recheck(task, receipt)
                allowed = True
            except (HarnessError, OSError, ValueError):
                allowed = False
            data = receipt.payload
            source = None
            expires_at = None
            if task.capability_ref == FIXED_JOB_CAPABILITY and allowed:
                from ..fixed_jobs import output_id

                conv = await self.repos.dialogue.get(
                    "conversations", task.conversation_id, Actor(scope_id=task.scope_id, actor_id=task.actor_id),
                )
                source = {"id": output_id(task.id), "project_id": conv["project_id"],
                          "path": data["logical_path"], "active": True}
                entry = await self.repos.dialogue.run_entry(task.id)
                expires_at = datetime.fromisoformat(entry["body"]["fixed_job"]["expires_at"])
            event = event_for(task.scope_id, data["logical_path"], data["output"],
                              data["lineage"], task.id, self.runtime_clock())
            if allowed and task.capability_ref in (TRANSFORM_CAPABILITY, RERUN_CAPABILITY) and data.get("output_model"):
                # Same immutable receipt as the Parquet. Only identifiers and
                # metrics, never source paths, source values or model prose.
                output = data["output"]
                event.payload["transform_review"] = {
                    "output_sha256": output["sha256"], "published_model": data["output_model"],
                    "input_version_count": len(data["lineage"]["input_versions"]),
                    "input_rows": {alias: sample.get("row_count")
                                   for alias, sample in (output.get("source_samples") or {}).items()},
                    "stages": [{"model": m["name"], "rows": m["row_count"],
                                "zero_columns": len(m.get("warnings") or [])} for m in output["models"]],
                }
            return TransformCommit(event, allowed, source, expires_at)
        if outcome.status is TaskStatus.FAILED and task.capability_ref == RERUN_CAPABILITY:
            try:
                chain, snapshot = await self.rerun_snapshot(task)
            except (HarnessError, ValueError, PermissionError):
                return None
            return TransformCommit(failed_event(task.scope_id, chain.subject_ref, snapshot["lineage"],
                                                task.id, outcome.error, self.runtime_clock()), True)
        return None

    async def execute_rerun(self, task, execution):
        try:
            sub, _ = await self.rerun_snapshot(task)
            manifest = await self._json(task.scope_id, task.actor_id, sub.baseline_ref)
            # Same authority, budget and action records as the model-facing tool.
            result = await self.gateway.invoke(execution, ToolCall(
                tool=TRANSFORM_TOOL, args=manifest["pipeline"], logical_key="transform",
            ))
        except (HarnessError, OSError, ValueError, KeyError) as exc:
            result = ToolOutcome(status=ToolStatus.FAILED, error=TaskError(code=ErrorCode.INVALID_REQUEST, message=str(exc)))
        return await self._verify_execution(task, result, "Recomputed the registered transformation.")

    async def execute_fixed_job(self, task, execution):
        try:
            _, logical = await self._fixed_job(task)
            result = await self.gateway.invoke(execution, ToolCall(
                tool=TRANSFORM_TOOL, args=self._fixed_arguments(logical).model_dump(mode="json"), logical_key="fixed-job",
            ))
        except (HarnessError, OSError, ValueError, KeyError) as exc:
            result = ToolOutcome(status=ToolStatus.FAILED, error=TaskError(code=ErrorCode.INVALID_REQUEST, message=str(exc)))
        return await self._verify_execution(task, result, "Verified full CSV column frequencies.")

    async def execute_order_refunds(self, task, execution):
        from ..order_refunds import plan_for

        try:
            spec, _ = await plan_for(self, task)
            result = await self.gateway.invoke(execution, ToolCall(
                tool=TRANSFORM_TOOL, args=spec.model_dump(mode="json"), logical_key="order-refunds",
            ))
        except (HarnessError, OSError, ValueError, KeyError) as exc:
            result = ToolOutcome(status=ToolStatus.FAILED, error=TaskError(code=ErrorCode.INVALID_REQUEST, message=str(exc)))
        return await self._verify_execution(task, result, "已核对两个确认月份的订单、退款和净额。")

    async def _verify_execution(self, task, result, summary):
        if result.status is not ToolStatus.SUCCEEDED:
            return TaskOutcome(status=TaskStatus.FAILED, error=result.error or TaskError(
                code=ErrorCode.TOOL_ERROR, message="registered transformation did not complete",
            ))
        verdict = await self.verifier.verify(CandidateResult(
            summary=summary,
            artifact_refs={"transform_manifest": result.artifact_refs[0]},
        ), task)
        if verdict.status is not VerificationStatus.PASSED:
            return TaskOutcome(status=TaskStatus.FAILED, verification_ref=verdict.id, error=TaskError(
                code=ErrorCode.VERIFICATION_FAILED, message="registered transformation could not be verified",
            ))
        return TaskOutcome(status=TaskStatus.SUCCEEDED, result_ref=verdict.result_ref, verification_ref=verdict.id,
                           artifact_refs=[verdict.result_ref])
