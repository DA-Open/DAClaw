"""Review version changes against a verified report without running a task."""
from hashlib import sha256

from .contracts import InvalidTransition, NotFound, canonical_json
from .dialogue_recovery import recovery_view
from .storage.runtime_controls import pause_keys

TABLE = "report_input_updates"


def _fingerprint(parts):
    return sha256(canonical_json(parts).encode()).hexdigest()


class ReportInputUpdates:
    def __init__(self, dialogue, events):
        self.dialogue, self.events = dialogue, events
        self.store = dialogue.store

    async def _compare(self, actor, cid, mid):
        conversation = await self.store.get("conversations", cid, actor)
        project = conversation["project_id"]
        if not project:
            raise NotFound("没有可检查的项目报告。")
        await self.store.get("projects", project, actor)
        report = await recovery_view(self.dialogue, actor, cid, mid)
        if report["reply_id"] != mid or not report["output"]["verified"] or not report["output"]["available"]:
            raise NotFound("没有可检查的已核验项目报告。")
        stage = report["workflow"]["transform"] if report.get("workflow") else report
        recorded = {}
        for item in stage["inputs"]:
            source_id = item["source_id"]
            if not source_id or source_id.startswith("att_") or item["used_revision"] is None or not item["version_event"]:
                # A local/temporary or unknown input has no equivalent current published source.
                return conversation, None, [], []
            identity = (item["used_revision"], item["version_event"])
            if source_id in recorded and recorded[source_id] != identity:
                return conversation, None, [], []
            recorded[source_id] = identity
        if not recorded:
            raise NotFound("这条回复没有可跟踪的项目表格输入。")
        try:
            pins = await self.dialogue.source_pins(actor, conversation, sorted(recorded))
        except (NotFound, PermissionError, InvalidTransition):
            return conversation, None, [], []
        revisions = []
        changes = []
        sources = []
        for pin in pins:
            source_id = pin["id"]
            used_revision, used_event = recorded[source_id]
            current = (pin["revision"], pin["event"], pin["sha256"])
            revisions.append((source_id, used_revision, used_event, current))
            sources.append({"source_id": source_id, "name": pin["name"], "revision": current[0]})
            if (used_revision, used_event) != current[:2]:
                changes.append({
                    "source_id": source_id, "name": pin["name"],
                    "used_revision": used_revision, "current_revision": current[0],
                })
        report_task = stage["current_task_id"]
        if report.get("workflow"):
            report_task = report["workflow"]["analysis"]["current_task_id"]
        return conversation, _fingerprint([cid, mid, report_task, revisions]), changes, sources

    async def _watch_paused(self, actor):
        keys = pause_keys(actor.scope_id, actor_id=actor.actor_id)
        return bool(set(keys).intersection(await self.events.pauses()))

    async def read(self, actor, cid, mid):
        conversation, fingerprint, changes, sources = await self._compare(actor, cid, mid)
        key = _fingerprint([actor.scope_id, actor.actor_id, conversation["project_id"], cid, mid])
        setting = await self.store.lookup(TABLE, key)
        result = {
            "paused": bool(setting and setting["paused"]), "watch_paused": await self._watch_paused(actor),
            "fingerprint": None, "changes": [], "sources": [], "project_id": conversation["project_id"],
        }
        if result["paused"] or result["watch_paused"]:
            return result | {"status": "paused"}
        if fingerprint is None:
            return result | {"status": "unavailable"}
        if not changes:
            return result | {"status": "current", "sources": sources}
        seen = setting and setting["acknowledged"] == fingerprint
        return result | {"status": "seen" if seen else "changed", "fingerprint": fingerprint,
                         "changes": changes, "sources": sources}

    async def update(self, actor, cid, mid, *, paused=None, seen_fingerprint=None):
        # Compare provenance and permissions outside the write transaction.
        conversation, fingerprint, changes, _ = await self._compare(actor, cid, mid)
        if seen_fingerprint is not None and (
            not changes or fingerprint != seen_fingerprint or await self._watch_paused(actor)
        ):
            raise InvalidTransition("当前输入已经变化或暂停，请刷新检查。")
        project = conversation["project_id"]
        key = _fingerprint([actor.scope_id, actor.actor_id, project, cid, mid])
        async with self.store.transaction() as tx:
            current = await tx.owned("conversations", cid, actor, lock=True)
            if current["project_id"] != project or current["cleared"] != conversation["cleared"]:
                raise InvalidTransition("原会话已变化，请刷新检查。")
            await tx.owned("projects", project, actor)
            setting = await tx.get(TABLE, key)
            if seen_fingerprint is not None and setting and setting["paused"]:
                raise InvalidTransition("此报告的提示已暂停。")
            settings = {"paused": paused} if paused is not None else {"acknowledged": seen_fingerprint}
            if setting is None:
                await tx.insert(TABLE, {
                    "id": key, "scope_id": actor.scope_id, "actor_id": actor.actor_id,
                    "project_id": project, "conversation_id": cid, "message_id": mid,
                    "paused": False, "acknowledged": None,
                } | settings)
            else:
                await tx.update(TABLE, key, settings)
        return await self.read(actor, cid, mid)
