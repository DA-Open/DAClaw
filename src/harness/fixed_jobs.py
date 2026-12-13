"""Admit one device-computed recipe to the original foreground dialogue."""

from datetime import datetime, timedelta

from .contracts import (
    Acceptance, AgentRole, IdempotencyConflict, InvalidRequest, NotFound, RunLane, TaskOrigin, TaskRequest,
    TaskStatus, TriggerType, VersionConflict,
)
from .dialogue import MAIN_PROFILE, digest, message_ids
from .fixed_job_recipe import MAX_INPUT_BYTES, RECIPE
from .personal.transform_types import FIXED_JOB_CAPABILITY, TRANSFORM_TOOL

JOB_TTL = timedelta(minutes=10)
TABLE = "device_table_syncs"


def enabled(policy, scope):
    flags = policy.features.get(scope)
    return bool(flags and flags.device_fixed_jobs and flags.local_devices and flags.table_sync
                and policy.check_tool(TRANSFORM_TOOL, scope_id=scope, role=AgentRole.MAIN,
                                      tool_policy_ref="main_tools@1", capability_ref=FIXED_JOB_CAPABILITY).allowed)


def output_id(task_id):
    return "source_" + digest(["fixed-job", task_id])[:32]


def grant_matches(conversation, job, sync, device, binding, current, now):
    if not (sync and device and binding and current and conversation and not conversation["archived"]
            and conversation["deleted_at"] is None and now < datetime.fromisoformat(job["expires_at"])
            and sync["revoked_at"] is None and device["revoked_at"] is None and binding["status"] == "active"
            and now < min(device["expires_at"], binding["expires_at"])
            and all((row["scope_id"], row["actor_id"], row["project_id"]) ==
                    (conversation["scope_id"], conversation["actor_id"], conversation["project_id"])
                    for row in (sync, device, binding))):
        return False
    return (sync["device_id"] == device["id"] == binding["device_id"] == job["device_id"]
            and sync["workspace_binding_id"] == binding["id"] == job["binding_id"]
            and sync["device_generation"] == device["generation"] == job["device_generation"]
            and sync["workspace_generation"] == binding["generation"] == job["binding_generation"]
            and sync["source_id"] == job["source_id"] and sync["format"] == "csv"
            and sync["revision"] == current.seq == job["revision"]
            and sync["sha256"] == current.payload["sha256"] == job["sha256"]
            and current.id == job["event_id"])


async def job_live(tx, conversation, job, logical, now):
    sync = await tx.get(TABLE, job["sync_id"])
    device = await tx.get("local_devices", job["device_id"])
    binding = await tx.get("workspace_bindings", job["binding_id"])
    current = await tx.dataset_version(conversation["scope_id"], logical)
    source = await tx.get("sources", job["source_id"])
    return (source and source["active"] and source["project_id"] == conversation["project_id"]
            and source["path"] == logical and grant_matches(conversation, job, sync, device, binding, current, now))


class FixedJobs:
    def __init__(self, dialogue):
        self.dialogue = dialogue
        self.syncs = dialogue.table_syncs
        self.store, self.clock = self.syncs.store, self.syncs.clock

    def enabled(self, actor):
        return self.dialogue.transform.versions is not None and enabled(self.syncs.devices.policy, actor.scope_id)

    def _require(self, actor):
        if not self.enabled(actor):
            raise NotFound("device fixed jobs are unavailable")

    async def _target(self, tx, actor, device, cid, sync_id):
        self._require(actor)
        conv = await tx.owned("conversations", cid, actor)
        row, expires = await self.syncs._bound(tx, actor, device, sync_id)
        if conv["kind"] != "project" or conv["archived"] or conv["project_id"] != row["project_id"]:
            raise NotFound("device job conversation is unavailable")
        logical, event = await self.syncs._target(tx, actor, row["project_id"], row["source_id"], lock_project=False)
        if row["format"] != "csv" or logical.suffix.lower() != ".csv":
            raise InvalidRequest("the fixed recipe requires one synced CSV")
        if event.payload["size_bytes"] > MAX_INPUT_BYTES:
            raise InvalidRequest("the synced CSV exceeds the 1 MiB recipe limit")
        if row["revision"] != event.seq or row["sha256"] != event.payload["sha256"]:
            raise VersionConflict("the project source is no longer at the synced revision")
        return conv, row, event, expires

    async def check(self, actor, device, conversation_id, sync_id):
        async with self.store.transaction() as tx:
            conv, sync, event, expires = await self._target(tx, actor, device, conversation_id, sync_id)
        return {"conversation_id": conv["id"], "project_id": conv["project_id"], "sync_id": sync_id,
                "source_id": sync["source_id"], "recipe": RECIPE, "revision": event.seq,
                "sha256": event.payload["sha256"], "expires_at": expires}

    @staticmethod
    def _key(key):
        return "fixed-job:" + digest(key)

    async def _prior(self, tx, actor, device, cid, sync_id, key):
        conv = await tx.owned("conversations", cid, actor)
        row = await tx.message_by_key(cid, self._key(key))
        if row:
            job = row["body"].get("fixed_job")
            if (row["position"] <= conv["cleared"] or not job or job["sync_id"] != sync_id or job["device_id"] != device["id"]
                    or job["device_generation"] != device["generation"]):
                raise NotFound("device job is unavailable")
        return row

    async def submit(self, actor, device, key, *, conversation_id, sync_id, recipe, column, revision, sha256, result):
        self._require(actor)
        identity = digest([sync_id, recipe, column, revision, sha256, result])
        async with self.store.transaction() as tx:
            prior = await self._prior(tx, actor, device, conversation_id, sync_id, key)
            if prior is None:
                conv, sync, event, expires = await self._target(tx, actor, device, conversation_id, sync_id)
        if prior is not None:
            if prior["body"]["request_hash"] != identity:
                raise IdempotencyConflict("the device job key belongs to a different result or input")
            return await self._view(actor, prior)
        if (revision, sha256) != (event.seq, event.payload["sha256"]):
            raise VersionConflict("the input changed before submission")
        job = {"sync_id": sync_id, "source_id": sync["source_id"], "device_id": device["id"],
               "device_generation": device["generation"], "binding_id": sync["workspace_binding_id"],
               "binding_generation": sync["workspace_generation"], "recipe": recipe, "column": column,
               "revision": revision, "sha256": sha256, "event_id": event.id, "result": result,
               "expires_at": min(expires, self.clock() + JOB_TTL).isoformat()}
        pin = {"id": sync["source_id"], "logical": event.subject_ref, "physical": event.payload["version_path"],
               "event": event.id, "revision": revision}
        body = {"text": "统计已同步 CSV 指定列的频数。", "mode": "transform", "reply_to": None,
                "sources": [pin], "selected": [pin], "notices": [], "request_hash": identity, "fixed_job": job}
        entry_key = self._key(key)
        durable_key = f"dialogue:{conversation_id}:{entry_key}"
        request = TaskRequest(
            request_key=durable_key, goal=body["text"], capability_ref=FIXED_JOB_CAPABILITY,
            limits=self.dialogue.tasks._config.default_limits, acceptance=Acceptance(required_artifacts=["transform_manifest"]),
            input_refs=[f"file:{pin['physical']}", f"dataset-version:{event.id}"],
            subject_ref=event.subject_ref, conversation_id=conversation_id,
        )
        origin = TaskOrigin(agent_role=AgentRole.MAIN, agent_profile_ref=MAIN_PROFILE, run_lane=RunLane.FOREGROUND,
                            trigger_type=TriggerType.USER, trigger_ref=durable_key)
        task = self.dialogue.tasks.prepare(request, actor, origin)
        row = await self.store.accept(actor, conv["id"], entry_key, body, task,
                                      workspace_waits=self.dialogue.workspace_waits, fixed_jobs=self)
        return await self._view(actor, row)

    async def require_live(self, tx, actor, conv, body):
        self._require(actor)
        pin, = body["selected"]
        if not await job_live(tx, conv, body["fixed_job"], pin["logical"], self.clock()):
            raise VersionConflict("the device grant or input revision changed")

    async def status(self, actor, device, conversation_id, sync_id, key):
        self._require(actor)
        async with self.store.transaction() as tx:
            row = await self._prior(tx, actor, device, conversation_id, sync_id, key)
        if row is None:
            raise NotFound("device job is unavailable")
        return await self._view(actor, row)

    async def _view(self, actor, row):
        job = row["body"]["fixed_job"]
        task = await self.dialogue.tasks.get(actor.scope_id, row["task_id"])
        source_id = revision = None
        available = False
        verified = task.status is TaskStatus.SUCCEEDED
        if verified:
            async with self.store.transaction() as tx:
                source, version = await tx.get("sources", output_id(task.id)), None
                if source:
                    version = await tx.dataset_version(actor.scope_id, source["path"])
                if version and version.task_id == task.id:
                    source_id, revision = source["id"], version.seq
            if source_id is not None and source["active"]:
                available = (await self.dialogue.source_view(actor, source))["available"]
        user, reply = message_ids(row)
        return {field: job[field] for field in ("recipe", "column", "revision", "sha256", "source_id")} | {
            "task_id": task.id, "message_id": user, "reply_id": reply, "conversation_id": row["conversation_id"],
            "events_url": f"/tasks/{task.id}/events", "status": task.status.value, "verified": verified,
            "published": source_id is not None, "available": available,
            "output_source_id": source_id, "output_revision": revision,
            "total_rows": job["result"]["total_rows"], "group_count": len(job["result"]["groups"]),
        }
