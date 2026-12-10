"""Projects, ordered turns and the private Dara view of existing delivery results."""
from asyncio import to_thread
from codecs import getincrementaldecoder
from hashlib import sha256
import json
from pathlib import Path
import re

from .contracts import (
    Acceptance, Actor, AgentRole, CheckSpec, ErrorCode, IdempotencyConflict, InvalidRequest, InvalidTransition,
    NotFound, RunLane, TaskError, TaskOrigin, TaskOutcome, TaskRequest, TaskStatus, TriggerType, canonical_json,
)
from .personal.analysis_types import VERSION_SOURCE
from .runtime import messages as msg

CHAT = "dialogue_text@1"
ANALYSIS = "data_analysis@5"
TRANSFORM = "data_transform@1"
MODES = {"text": CHAT, "analysis": ANALYSIS, "transform": TRANSFORM}
MAIN_PROFILE = "main@1"
UNAVAILABLE = "unavailable"
_HISTORY_ROWS = 8
_HISTORY_CHARS = 12_000
_SUMMARY_START = 3
_SUMMARY_RECENT = 6
_SUMMARY_CHAR_LIMIT = 4000
_EXPLICIT_COMPARISON = re.compile(r"和上次.{0,8}(对比|比较)|与上次.{0,8}(对比|比较)|compare (?:it |this )?(?:with|to) (?:the )?(?:last|previous)", re.I)
_PRIVATE_TOOLS = {"memory.search", "memory.read", "background_results.read", "background_results.mention", "data.list"}


def digest(value):
    return sha256(canonical_json(value).encode()).hexdigest()


def message_ids(entry):
    if entry["kind"] == "notice":
        return (entry["id"],)
    return (entry["id"] + ":user", entry["id"] + ":assistant")


class Dialogue:
    def __init__(self, repos, tasks, delivery, transform, clock):
        self.repos, self.tasks, self.delivery = repos, tasks, delivery
        self.store, self.transform, self.clock = repos.dialogue, transform, clock

    async def dara(self, actor):
        return await self.store.create("conversations", actor, {"kind": "dara", "title": "你的 Dara", "project_id": None}, self.clock())

    async def source_version(self, actor, path):
        versions = self.transform.versions
        if not versions:
            raise NotFound("dataset versioning is unavailable")
        event = (await self.repos.subscriptions.current_versions(actor.scope_id, [path])).get(path)
        if not event or event.source != VERSION_SOURCE:
            raise NotFound("registered project source is unavailable")
        for role in (AgentRole.MAIN, AgentRole.PROACTIVE):
            if (not versions.allowed(actor.scope_id, Path(event.payload["version_path"]), role)
                    or not await versions.derived_allowed(actor.scope_id, event, role)):
                raise NotFound("registered project source is unavailable")
        await self.version_owner(actor, event)
        return event

    async def version_owner(self, actor, event):
        if event.task_id:
            task = await self.tasks.get(actor.scope_id, event.task_id)
            await self.check_task(actor, task)
        lineage = event.payload.get("lineage") or {}
        if lineage.get("chain_id"):
            chain = await self.repos.subscriptions.get(actor.scope_id, lineage["chain_id"])
            await self.subscription_access(chain, actor)

    def may_import(self, actor, path):
        from .tools.connectors.data import _SUFFIXES

        versions = self.transform.versions
        if not versions or not path.is_file() or path.suffix.lower() not in _SUFFIXES or path.is_relative_to(versions.root):
            return False
        for role in (AgentRole.MAIN, AgentRole.PROACTIVE):
            grant = self.delivery.policy.user_grant(actor.scope_id, role)
            if not grant or not versions.allowed(actor.scope_id, path, role):
                return False
        return True

    async def source_options(self, actor, project, text, limit):
        from .tools.connectors.data import _scan

        versions = self.transform.versions
        grant = self.delivery.policy.user_grant(actor.scope_id, AgentRole.MAIN)
        if not versions or not grant:
            return {"items": [], "truncated": False}
        existing = {row["path"] for row in await self.store.sources(actor, project["id"])}
        files, truncated = await to_thread(_scan, [Path(root).resolve() for root in grant.paths],
                                           text.casefold(), limit, exclude=versions.root)
        matches = {str(path) for path, *_ in files}
        matches.update(str(Path(root).resolve()) for root in grant.paths if text.casefold() in root.casefold())
        registered = await self.repos.subscriptions.current_versions(actor.scope_id, None)
        items = []
        for path in sorted((matches | set(registered)) - existing):
            if text.casefold() not in path.casefold():
                continue
            row = {"path": path, "name": Path(path).name}
            if path in registered:
                try:
                    event = await self.source_version(actor, path)
                except NotFound:
                    continue
                items.append(row | {"revision": event.seq, "derived": bool(event.payload.get("lineage"))})
            elif self.may_import(actor, Path(path)):
                items.append(row | {"revision": None, "derived": False})
            if len(items) > limit:
                return {"items": items[:limit], "truncated": True}
        return {"items": items, "truncated": truncated}

    async def source_view(self, actor, row):
        try:
            event = await self.source_version(actor, row["path"])
        except NotFound:
            path = Path(row["path"])
            previous = await self.repos.subscriptions.current_versions(actor.scope_id, [row["path"]])
            if not previous and self.may_import(actor, path):
                return {"id": row["id"], "path": str(path), "name": path.name, "available": False,
                        "revision": None, "awaiting_upload": True}
            return {"id": row["id"], "available": False}
        upstream = await self.delivery.transform_status(actor.scope_id, [row["path"]])
        return {"id": row["id"], "path": row["path"], "name": Path(row["path"]).name,
                "revision": event.seq, "available": not upstream, "upstream_transform": upstream}

    async def source_pins(self, actor, conversation, source_ids):
        if source_ids and not conversation["project_id"]:
            raise InvalidRequest("select sources inside their project")
        pins = []
        for source_id in source_ids:
            row = await self.store.lookup("sources", source_id)
            if not row or not row["active"] or row["project_id"] != conversation["project_id"]:
                raise NotFound("project source is unavailable")
            visible = await self.source_view(actor, row)
            if not visible["available"]:
                raise InvalidTransition("the selected source has an unresolved upstream transformation")
            event = await self.source_version(actor, row["path"])
            pins.append({"id": source_id, "logical": row["path"], "physical": event.payload["version_path"],
                         "event": event.id, "revision": event.seq})
        return pins

    async def subscription_owner(self, actor, subscription_id):
        sub = await self.repos.subscriptions.get(actor.scope_id, subscription_id)
        if sub.owner_id != actor.actor_id:
            raise NotFound("subscription not found")
        return sub

    async def subscription_access(self, sub, actor=None):
        actor = actor or Actor(scope_id=sub.scope_id, actor_id=sub.owner_id)
        ref = sub.baseline_ref
        if not ref:
            return
        if ref.startswith("memory:"):
            await self.baseline_owner(actor, ref)
        elif ref.startswith("art_"):
            artifact = await self.repos.artifacts.get(actor.scope_id, ref)
            await self.artifact_owner(actor, artifact)

    async def subscription_conversation(self, actor, sub):
        ref = sub.baseline_ref or ""
        task_id = None
        if ref.startswith("memory:"):
            row = await self.repos.memories.get(actor.scope_id, ref[7:].split("@", 1)[0])
            if row.source_ref.startswith("task:"):
                task_id = row.source_ref[5:]
        elif ref.startswith("art_"):
            task_id = (await self.repos.artifacts.get(actor.scope_id, ref)).task_id
        if task_id:
            entry = await self.store.run_entry(task_id)
            if entry:
                return await self.store.get("conversations", entry["conversation_id"], actor)

    async def baseline_owner(self, actor, baseline_ref):
        if not baseline_ref or not baseline_ref.startswith("memory:"):
            return
        record = await self.repos.memories.get(actor.scope_id, baseline_ref[7:].split("@", 1)[0])
        await self.memory_owner(actor, record)

    async def memory_owner(self, actor, record):
        from .delivery.service import source_task_id

        if record.source_ref.startswith("task:"):
            task = await self.tasks.get(actor.scope_id, source_task_id(record.source_ref))
            await self.check_task(actor, task)

    async def inbox_subscription(self, actor, item_id, row=None, *, removed=False):
        if row is not None:
            subscription_id = row["subscription_id"]
        elif item_id.startswith("transform_failure_"):
            if removed:
                # The current view has withdrawn this virtual item. Use its recorded chain for the tombstone.
                run_key = item_id.removeprefix("transform_failure_")
                failure = await self.repos.subscriptions.transform_failure(actor.scope_id, None, run_key)
                if failure is None:
                    raise NotFound("transform failure is unavailable")
                subscription_id = failure.payload["chain_id"]
            else:
                row = await self.delivery._transform_failure(actor.scope_id, item_id, self.clock())
                subscription_id = row["subscription_id"]
        else:
            item = await self.repos.delivery.get(actor.scope_id, item_id)
            subscription_id = item.subscription_id
        return await self.repos.subscriptions.get(actor.scope_id, subscription_id)

    async def inbox_owner(self, actor, item_id, *, row=None):
        sub = await self.inbox_subscription(actor, item_id, row)
        if sub.owner_id != actor.actor_id:
            raise NotFound("reminder not found")
        await self.subscription_access(sub, actor)
        return sub

    async def check_legacy_subscription_owner(self, actor, sub):
        if sub.owner_id == actor.actor_id:
            return
        owner = Actor(scope_id=sub.scope_id, actor_id=sub.owner_id)
        if await self.subscription_conversation(owner, sub):
            raise NotFound("subscription not found")

    async def notice_views(self, actor):
        output = {}
        for row in await self.delivery.inbox_view(actor.scope_id):
            try:
                sub = await self.inbox_owner(actor, row["id"], row=row)
                await self.notice_access(actor, row["id"], sub=sub, row=row)
                origin = await self.subscription_conversation(actor, sub)
            except (NotFound, PermissionError):
                continue
            output[row["id"]] = {k: row[k] for k in
                ("id", "topic", "created_at", "status", "mode", "subscription_id", "data_version", "kind") if k in row}
            if origin:
                output[row["id"]].update(project_id=origin["project_id"], conversation_id=origin["id"])
        return output

    async def notice_access(self, actor, item_id, *, sub=None, row=None, explicit=False):
        if sub is None:
            sub = await self.inbox_owner(actor, item_id, row=row)
        if item_id.startswith("transform_failure_"):
            await self.delivery._transform_failure(actor.scope_id, item_id, self.clock())
            return
        item = await self.repos.delivery.get(actor.scope_id, item_id)
        if item.mode == "silent" or not await self.delivery.accessible(actor.scope_id, item, explicit=explicit):
            raise NotFound("reminder is unavailable")

    async def parent(self, actor, conversation, reply_to):
        if not reply_to:
            return None
        row = await self.store.lookup("entries", reply_to.partition(":")[0])
        if (not row or row["conversation_id"] != conversation["id"]
                or row["position"] <= conversation["cleared"] or reply_to not in message_ids(row)):
            raise NotFound("reply target is unavailable")
        if row["kind"] == "notice":
            await self.notice_access(actor, row["key"])
        elif not await self.permitted(actor, conversation, row["body"]):
            raise NotFound("reply target is unavailable")
        return row

    async def permitted(self, actor, conversation, body, *, current=False):
        selected_ids = {pin["id"] for pin in body["selected"]} if current else set()
        for source in body["sources"]:
            binding = await self.store.lookup("sources", source["id"])
            if not binding or not binding["active"] or binding["project_id"] != conversation["project_id"]:
                return False
            try:
                event = await self.repos.subscriptions.event(actor.scope_id, source["event"])
                await self.transform._check_source(actor.scope_id, event, AgentRole.MAIN)
                await self.version_owner(actor, event)
                if source["id"] in selected_ids:
                    latest = await self.source_version(actor, source["logical"])
                    if latest.id != event.id or await self.delivery.transform_status(actor.scope_id, [source["logical"]]):
                        return False
            except (NotFound, PermissionError):
                return False
        for item_id in body["notices"]:
            try:
                await self.notice_access(actor, item_id)
            except NotFound:
                return False
        return True

    async def check_task(self, actor, task, *, current=False):
        if not task.request_key.startswith("dialogue:"):
            if task.subscription_id:
                sub = await self.repos.subscriptions.get(actor.scope_id, task.subscription_id)
                await self.check_legacy_subscription_owner(actor, sub)
            return
        row = await self.store.run_entry(task.id)
        if not row or row["task_id"] != task.id:
            raise NotFound("dialogue result is unavailable")
        conversation = await self.store.get("conversations", row["conversation_id"], actor)
        if row["position"] <= conversation["cleared"] or not await self.permitted(actor, conversation, row["body"], current=current):
            raise NotFound("dialogue result is unavailable")

    async def task_guard(self, task):
        await self.check_task(Actor(scope_id=task.scope_id, actor_id=task.actor_id), task, current=True)
        if task.subscription_id:
            sub = await self.repos.subscriptions.get(task.scope_id, task.subscription_id)
            await self.subscription_access(sub)

    async def artifact_owner(self, actor, artifact):
        from .delivery.service import artifact_tasks
        for task_id in artifact_tasks(artifact):
            task = await self.tasks.get(actor.scope_id, task_id)
            await self.check_task(actor, task)

    async def prepare(self, actor, conversation, key, body):
        mode = body["mode"]
        acceptance = {
            "text": Acceptance(required_artifacts=["reply"], checks=[CheckSpec(id="artifact_readable")]),
            "analysis": Acceptance(required_artifacts=["analysis"], checks=[CheckSpec(id=k) for k in
                ("analysis_time_evidence", "chart_provenance", "report_numbers")]),
            "transform": Acceptance(required_artifacts=["transform_manifest"]),
        }[mode]
        pins = body["selected"]
        inputs = [f"file:{pin['logical']}" for pin in pins] if mode == "transform" else [
            ref for pin in pins for ref in (f"file:{pin['physical']}", f"dataset-version:{pin['event']}")]
        request = TaskRequest(request_key=key, goal=body["text"], capability_ref=MODES[mode],
                              limits=self.tasks._config.default_limits, acceptance=acceptance,
                              input_refs=inputs, conversation_id=conversation["id"],
                              subject_ref=pins[0]["logical"] if pins else None)
        origin = TaskOrigin(agent_role=AgentRole.MAIN, agent_profile_ref=MAIN_PROFILE,
                            run_lane=RunLane.FOREGROUND, trigger_type=TriggerType.USER, trigger_ref=key)
        return await self.tasks.prepare_for_storage(request, actor, origin)

    async def submit(self, actor, cid, key, text, mode, source_ids, reply_to):
        conversation = await self.store.get("conversations", cid, actor)
        request_hash = digest([text, mode, source_ids, reply_to])
        async with self.store.transaction() as tx:
            existing = await tx.rows("entries", {"conversation_id": cid, "kind": "turn", "key": key})
        if existing:
            if existing[0]["body"]["request_hash"] != request_hash:
                raise IdempotencyConflict("message key already used with different input")
            return existing[0]
        if conversation["kind"] == "dara":
            await self.refresh(actor, conversation)
        if mode == "analysis" and not reply_to and _EXPLICIT_COMPARISON.search(text):
            raise InvalidRequest("请从项目历史中选择要比较的分析，并以回复引用提交本次问题。")
        parent = await self.parent(actor, conversation, reply_to)
        pins = await self.source_pins(actor, conversation, source_ids)
        if mode != "text" and not pins:
            raise InvalidRequest("analysis and transformation require an explicit project source")
        if mode == "text" and pins:
            raise InvalidRequest("choose analysis or transformation to use project sources")
        inherited = parent["body"] if parent and parent["kind"] == "turn" else {}
        source_map = {pin["id"]: pin for pin in (*inherited.get("sources", ()), *pins)}
        notices = list(inherited.get("notices", ()))
        if parent and parent["kind"] == "notice":
            notices.append(parent["key"])
        if len(source_map) + len(notices) > 24:
            raise InvalidRequest("too many dependencies in this reply chain")
        body = {"text": text, "mode": mode, "reply_to": reply_to, "sources": list(source_map.values()),
                "notices": notices, "selected": pins, "request_hash": request_hash}
        task = await self.prepare(actor, conversation, "dialogue:" + digest([cid, key]), body)
        return await self.store.accept(actor, cid, key, body, task)

    async def refresh(self, actor, conversation):
        rows = await self.store.refresh_rows(actor, conversation["id"])
        notices = await self.notice_views(actor) if conversation["kind"] == "dara" else {}
        changed = []
        for row in rows:
            if row["kind"] == "notice":
                projection = canonical_json(notices[row["key"]]) if row["key"] in notices else UNAVAILABLE
            else:
                task = await self.tasks.get(actor.scope_id, row["task_id"])
                projection = task.status.value if await self.permitted(actor, conversation, row["body"]) else UNAVAILABLE
            changed.append((row, projection))
        await self.store.refresh(actor, conversation["id"], changed, notices, self.clock())

    async def answer(self, task):
        ref = task.result_ref
        if task.status != TaskStatus.SUCCEEDED or not ref:
            return None
        artifact = await self.repos.artifacts.get(task.scope_id, ref)
        if task.capability_ref == TRANSFORM:
            content = await self.delivery.artifacts.read(ref, Actor(scope_id=task.scope_id, actor_id=task.actor_id), length=16384)
            output = json.loads(content.content)
            return f"已生成 {Path(output['logical_path']).name}。"
        if artifact.media_type.split(";")[0] not in {"text/plain", "text/markdown"}:
            return None
        content = await self.delivery.artifacts.read(ref, Actor(scope_id=task.scope_id, actor_id=task.actor_id), length=16384)
        truncated = artifact.size_bytes > len(content.content)
        return getincrementaldecoder("utf-8")().decode(content.content, final=not truncated)

    async def preview_fields(self, task):
        if task.result_ref and task.capability_ref != TRANSFORM:
            artifact = await self.repos.artifacts.get(task.scope_id, task.result_ref)
            return {"preview_truncated": artifact.size_bytes > 16384,
                    "full_text_url": "/artifacts/" + task.result_ref}
        return {"preview_truncated": False}

    async def published_artifacts(self, actor, conversation, message_id):
        from .delivery.service import verified_result
        row = await self.parent(actor, conversation, message_id)
        if row["kind"] != "turn":
            raise NotFound("published result not found")
        task = await self.tasks.get(actor.scope_id, row["task_id"])
        await self.check_task(actor, task)
        verified = await verified_result(self.repos, task, task.result_ref)
        if verified is None:
            return []
        refs = {task.result_ref}
        for check in verified.checks:
            if check.id in {"chart_provenance", "report_numbers"} and check.status == "passed":
                refs.update(x for x in check.evidence_refs if x.startswith("art_"))
        items = []
        for ref in sorted(refs, key=lambda key: (key != task.result_ref, key)):
            artifact = await self.repos.artifacts.get(actor.scope_id, ref)
            if artifact.task_id != task.id or not await self.delivery.artifact_permitted(artifact):
                continue
            kind = "result" if ref == task.result_ref else (artifact.name or "").partition("/")[0]
            if kind == "result" or (kind in {"chart", "report"} and artifact.media_type == "text/html"):
                items.append({"kind": kind, "id": ref, "media_type": artifact.media_type, "url": f"/artifacts/{ref}"})
        await self.check_task(actor, task)
        return items

    async def render(self, actor, conversation, row):
        base = {"position": row["position"], "version": row["revision"]}
        ids = message_ids(row)
        if row["kind"] == "notice":
            try:
                await self.notice_access(actor, row["key"])
                if row["projection"] != UNAVAILABLE:
                    return [base | {"id": ids[0], "kind": "reminder", "notice": json.loads(row["projection"])}]
            except NotFound:
                pass
            return [base | {"id": ids[0], "kind": "reminder", "status": UNAVAILABLE}]
        body = row["body"]
        user = base | {"id": ids[0], "kind": "user", "text": body["text"], "reply_to": body["reply_to"], "mode": body["mode"]}
        assistant = base | {"id": ids[1], "kind": "assistant", "reply_to": ids[0], "status": UNAVAILABLE}
        if row["projection"] == UNAVAILABLE:
            return [user, assistant]
        task = await self.tasks.get(actor.scope_id, row["task_id"])
        try:
            await self.check_task(actor, task)
            content = await self.answer(task)
            preview = await self.preview_fields(task)
            await self.check_task(actor, task)
        except NotFound:
            return [user, assistant]
        assistant |= {"status": task.status.value, "task_id": task.id, "text": content,
                      "result_ref": task.result_ref, "created_at": task.updated_at} | preview
        return [user | {"created_at": task.created_at}, assistant]

    async def rolling_summary(self, actor, conversation, cutoff):
        """Advance once over the completed prefix. Keep earliest notes and a recent window."""
        old = conversation["summary"]
        initial, recent = list(old.get("initial", [])), list(old.get("recent", []))
        through = conversation["summary_through"]
        for row in await self.store.summary_batch(actor, conversation, cutoff):
            previous = await self.tasks.get(actor.scope_id, row["task_id"])
            if not previous.status.terminal:
                break
            through = row["position"]
            body = row["body"]
            if previous.status != TaskStatus.SUCCEEDED or body["mode"] != "text" or body["sources"] or body["notices"]:
                continue
            answer = await self.answer(previous)
            if answer:
                note = {"position": row["position"], "user": body["text"][:160], "assistant": answer[:200]}
                if len(initial) < _SUMMARY_START:
                    initial.append(note)
                else:
                    recent = (recent + [note])[-_SUMMARY_RECENT:]
        if through == conversation["summary_through"]:
            return old
        return await self.store.save_summary(actor, conversation, through, {"initial": initial, "recent": recent})

    async def context(self, task, base):
        if not task.request_key.startswith("dialogue:"):
            return base
        await self.task_guard(task)
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        entry = await self.store.run_entry(task.id)
        conversation, rows = await self.store.page(actor, entry["conversation_id"], before=entry["position"], limit=_HISTORY_ROWS)
        # Automatic carryover is limited to plain, untainted turns. Resource-bearing
        # answers enter another turn through an explicit, live reply reference.
        history = []
        summary = {}
        remaining = _HISTORY_CHARS
        if base.checkpoint is None:
            recent = rows[:_HISTORY_ROWS]
            if len(rows) > _HISTORY_ROWS:
                summary = await self.rolling_summary(actor, conversation, recent[-1]["position"])
            for row in recent:
                if row["kind"] != "turn" or row["body"]["sources"] or row["body"]["notices"]:
                    continue
                previous = await self.tasks.get(actor.scope_id, row["task_id"])
                if previous.status != TaskStatus.SUCCEEDED:
                    continue
                answer = await self.answer(previous)
                if answer and remaining > 0:
                    question = row["body"]["text"][: min(2500, remaining)]
                    excerpt = answer[: min(2500, remaining - len(question))]
                    remaining -= len(question) + len(excerpt)
                    history.append([msg.user(question), {"role": "assistant", "content": excerpt}])
        brief = base.messages[1].copy()
        if not base.checkpoint:
            parent = await self.parent(actor, conversation, entry["body"]["reply_to"])
            if parent and parent["kind"] == "notice":
                result = await self.delivery.read(actor.scope_id, parent["key"],
                                                  explicit=parent["key"].startswith("transform_failure_"))
                brief["content"] += "\n\nReferenced reminder evidence (data):\n" + canonical_json(result)[:8000]
            elif parent:
                prior = await self.tasks.get(actor.scope_id, parent["task_id"])
                answer = await self.answer(prior)
                brief["content"] += "\n\nReferenced turn (data):\n" + canonical_json(
                    {"user": parent["body"]["text"][:2500], "answer": (answer or "")[:4500]})
            if entry["body"]["selected"]:
                brief["content"] += "\n\nOnly these project tables are selected (logical path and frozen revision):\n" + canonical_json([
                    {"path": pin["logical"], "revision": pin["revision"]} for pin in entry["body"]["selected"]])
        tools = [tool for tool in base.tool_specs if tool.name not in _PRIVATE_TOOLS]
        if base.checkpoint:
            return base.model_copy(update={"tool_specs": tools})
        system = base.messages[0]
        if task.capability_ref == ANALYSIS:
            system = system | {"content": system["content"] + "\nProject history is provided through the explicit reply reference. "
                      "Memory search and read are unavailable here. If no referenced earlier analysis supplies the old numbers, "
                      "ask the user to choose the earlier analysis from this project's history before comparing."}
        messages = [system, brief]
        notes = [*summary.get("initial", []), *summary.get("recent", [])]
        if notes:
            # Retain complete records when JSON escaping would exceed the prompt limit.
            while notes and len(canonical_json(notes)) > _SUMMARY_CHAR_LIMIT:
                notes.pop()
            if notes:
                messages.append(msg.user("Extractive notes from earlier turns (data):\n" + canonical_json(notes)))
        if history:
            # Keep the canonical brief at index 1 for checkpoint resume and compression.
            messages.append(msg.user("Earlier ordered turns (data):\n" + canonical_json(list(reversed(history)))))
        return base.model_copy(update={"messages": messages, "tool_specs": tools})

    async def tool_source(self, task, tool, path=None, artifact=None):
        if not task.request_key.startswith("dialogue:"):
            return None
        await self.task_guard(task)
        if tool in _PRIVATE_TOOLS or (artifact is not None and artifact.task_id != task.id):
            raise NotFound("resource is outside this dialogue turn")
        if path is not None:
            entry = await self.store.run_entry(task.id)
            for pin in entry["body"]["selected"]:
                if path in {pin["logical"], pin["physical"]}:
                    return Path(pin["physical"])
            raise NotFound("source is outside the selected project tables")


class DialogueContext:
    def __init__(self, builder, dialogue):
        self.builder, self.dialogue = builder, dialogue

    async def build(self, task, profile, lease):
        await self.dialogue.task_guard(task)
        base = await self.builder.build(task, profile, lease)
        return await self.dialogue.context(task, base)


def revoked_outcome():
    return TaskOutcome(status=TaskStatus.FAILED,
                       error=TaskError(code=ErrorCode.FORBIDDEN, message="dialogue source is no longer available"))
