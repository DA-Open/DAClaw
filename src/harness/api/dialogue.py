"""HTTP contract for owner-authenticated conversations and projects."""
import base64
import binascii
from datetime import datetime, timedelta
import hmac
import json
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..contracts import FeedbackState, InvalidRequest, InvalidTransition, NotFound, canonical_json
from ..dialogue import MODES, message_ids
from ..dialogue_skills import Skill, catalog
from .inbox_cursor import InboxCursor
from .proactive import Ack, Preferences, preference_changes
from ..personal.dialogue_profile import watches


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectIn(_Input):
    name: str = Field(min_length=1, max_length=100)


class SourceIn(_Input):
    path: str = Field(min_length=1, max_length=2048)


class ConversationIn(_Input):
    title: str = Field(default="新对话", min_length=1, max_length=120)
    project_id: str | None = Field(default=None, max_length=64)


class ConversationPatch(_Input):
    archived: bool


class MessageIn(_Input):
    text: str = Field(min_length=1, max_length=8000)
    reply_to: str | None = Field(default=None, max_length=80)
    mode: Literal["text", "analysis", "transform"] = "text"
    skills: list[Skill] | None = Field(default=None, max_length=4)
    attachment_ids: list[str] = Field(default_factory=list, max_length=4)
    source_ids: list[str] = Field(default_factory=list, max_length=12)

    @field_validator("text")
    @classmethod
    def nonempty(cls, text):
        if not text.strip():
            raise ValueError("message is empty")
        return text

    @field_validator("source_ids")
    @classmethod
    def distinct_sources(cls, ids):
        if len(set(ids)) != len(ids):
            raise ValueError("source IDs must be unique")
        return ids


class BrowseIn(_Input):
    cursor: str = Field(max_length=128)


class ConfirmationIn(_Input):
    token: str = Field(min_length=1, max_length=16000)


class ProposalIn(_Input):
    subscription_id: str = Field(max_length=80)
    operation: Literal["pause", "resume", "preferences", "revoke"]
    preferences: Preferences | None = None


def _idempotency(key):
    if not key or not key.strip() or len(key) > 200:
        raise InvalidRequest("Idempotency-Key header is required (1-200 characters)")
    return key.strip()


def _actor(request):
    return request.state.actor


def _conversation(row):
    hidden = {"scope_id", "actor_id", "sequence", "seen", "cleared", "summary_through", "summary", "deleted_at"}
    return {key: value for key, value in row.items() if key not in hidden}


def _list_cursor(cursor):
    if cursor is None:
        return None
    parts = cursor.split("~")
    if len(parts) == 2:
        pinned, (stamp, key) = None, parts
    elif len(parts) == 3 and parts[0] in {"0", "1"}:
        flag, stamp, key = parts
        pinned = flag == "1"
    else:
        raise InvalidRequest("invalid list cursor")
    try:
        when = datetime.fromisoformat(stamp)
        if not key or when.tzinfo is None:
            raise ValueError
        return pinned, when, key
    except ValueError:
        raise InvalidRequest("invalid list cursor") from None


def _list_view(rows, limit):
    last = rows[limit-1] if len(rows) > limit else None
    return {"items": [_conversation(row) for row in rows[:limit]],
            "before": ("~".join((str(int(last["pinned"])), last.get("activity_at", last["created_at"]).isoformat(),
                                 last["id"]))) if last else None}


def _submission(entry):
    user, assistant = message_ids(entry)
    return {"message_id": user, "reply_id": assistant, "task_id": entry["task_id"],
            "events_url": "/tasks/" + entry["task_id"] + "/events"}


def routes(system):
    router = APIRouter()
    dialogue, store = system.dialogue, system.dialogue.store
    from . import dialogue_attachments
    router.include_router(dialogue_attachments.routes(system))
    cursor = InboxCursor(system.config.artifact_root)

    def namespace(actor, identity, direction):
        return canonical_json(["dialogue", actor.scope_id, actor.actor_id, identity, direction])

    def sign(actor, cid, data):
        payload = canonical_json(data).encode()
        signature = hmac.digest(cursor._key, namespace(actor, cid, "action").encode() + payload, "sha256")
        return base64.urlsafe_b64encode(signature + payload).decode()

    def confirmed(actor, cid, token):
        try:
            combined = base64.b64decode(token, altchars=b"-_", validate=True)
            signature, payload = combined[:32], combined[32:]
            data = json.loads(payload)
            if not hmac.compare_digest(token, sign(actor, cid, data)) or system.clock().timestamp() > data["expires_at"]:
                raise ValueError
            return signature.hex(), data
        except (KeyError, TypeError, ValueError, binascii.Error):
            raise InvalidRequest("invalid or expired action confirmation") from None

    async def proposal(actor, cid, payload):
        conversation = await store.get("conversations", cid, actor)
        if conversation["kind"] == "ordinary":
            raise InvalidRequest("subscription changes require Dara or a project conversation")
        sub = await dialogue.subscription_owner(actor, payload.subscription_id)
        await dialogue.subscription_access(sub, actor)
        origin = await dialogue.subscription_conversation(actor, sub)
        if conversation["project_id"] and (not origin or origin["project_id"] != conversation["project_id"]):
            raise NotFound("subscription is outside this project")
        if sub.status == "revoked":
            raise NotFound("subscription not found")
        if payload.operation == "revoke" and sub.capability_ref != "analysis_watch@1":
            raise InvalidRequest("only metric watches can be unfollowed here")
        changes = None
        if payload.operation == "preferences":
            if payload.preferences is None:
                raise InvalidRequest("preferences are required")
            changes = preference_changes(payload.preferences)
            if not changes:
                raise InvalidRequest("choose at least one subscription preference")
            try:
                await system.proactive.validate_preferences(sub, changes, system.clock(), expected_version=sub.version)
            except (PermissionError, ValueError) as exc:
                raise InvalidRequest(str(exc)) from exc
            changes = json.loads(payload.preferences.model_dump_json(include=set(changes)))
        elif payload.preferences is not None:
            raise InvalidRequest("preferences require the preferences operation")
        data = {"subscription_id": sub.id, "operation": payload.operation, "changes": changes,
                "expected_version": sub.version, "expires_at": (system.clock() + timedelta(minutes=10)).timestamp()}
        if payload.operation in {"pause", "resume"}:
            data["expected_pause_revision"] = await system.repos.events.pause_revision(f"subscription:{sub.id}")
        return data | {"status": "confirmation_required", "confirmation_token": sign(actor, cid, data)}

    @router.get("/dialogue/skills")
    async def skills_catalog(request: Request):
        return {"items": catalog(system.policy, _actor(request), MODES, vision_available=dialogue.vision_enabled)}

    @router.post("/projects", status_code=201)
    async def project(payload: ProjectIn, request: Request):
        return _conversation(await store.create("projects", _actor(request), payload.model_dump(), system.clock()))

    @router.get("/projects")
    async def projects(request: Request, before: str | None = Query(None, max_length=128),
                       limit: int = Query(50, ge=1, le=100)):
        rows = await store.listing("projects", _actor(request), before=_list_cursor(before), limit=limit + 1)
        return _list_view(rows, limit)

    @router.get("/projects/{project_id}")
    async def get_project(project_id: str, request: Request):
        return _conversation(await store.get("projects", project_id, _actor(request)))

    @router.get("/projects/{project_id}/sources")
    async def sources(project_id: str, request: Request):
        actor = _actor(request)
        return {"items": [await dialogue.source_view(actor, row) for row in await store.sources(actor, project_id)]}

    @router.get("/projects/{project_id}/available-sources")
    async def available(project_id: str, request: Request, q: str = Query("", max_length=160),
                        limit: int = Query(50, ge=1, le=100)):
        actor = _actor(request)
        project = await store.get("projects", project_id, actor)
        return await dialogue.source_options(actor, project, q.strip(), limit)

    @router.put("/projects/{project_id}/sources/{source_id}/versions", status_code=202)
    async def version(project_id: str, source_id: str, request: Request,
                      key: str | None = Header(None, alias="Idempotency-Key")):
        actor = _actor(request)
        project = await store.get("projects", project_id, actor)
        row = await store.lookup("sources", source_id)
        key = _idempotency(key)
        if not row or not row["active"] or row["project_id"] != project["id"]:
            raise NotFound("project source is unavailable")
        path = row["path"]
        current = (await system.repos.subscriptions.current_versions(actor.scope_id, [path])).get(path)
        if current and current.payload.get("lineage"):
            raise InvalidTransition("use the registered transformation to publish a derived table")
        if current:
            await dialogue.source_version(actor, path)
        elif not dialogue.may_import(actor, Path(path)):
            raise NotFound("source is outside the import catalog")
        try:
            from ..dialogue_attachments import private_parts, replace_project_version
            if private_parts(dialogue.transform.versions, path):
                event = await replace_project_version(dialogue, actor, project_id, path, key, request.stream())
            else:
                event = await system.proactive.versions.upload(actor.scope_id, path, key, request.stream())
        except PermissionError:
            raise NotFound("project source is unavailable") from None
        except ValueError as exc:
            raise InvalidRequest(str(exc)) from exc
        tasks = await system.proactive.on_event(event)
        return {"revision": event.seq, "event_id": event.id, "tasks": tasks, "sha256": event.payload["sha256"]}

    @router.post("/projects/{project_id}/sources", status_code=201)
    async def bind(project_id: str, payload: SourceIn, request: Request):
        actor = _actor(request)
        await store.get("projects", project_id, actor)
        path = Path(payload.path)
        if not path.is_absolute() or ".." in path.parts:
            raise InvalidRequest("a project source must use a registered logical path")
        normalized = str(path.resolve())
        from ..dialogue_attachments import owner_matches, private_parts
        parts = private_parts(dialogue.transform.versions, normalized)
        if parts:
            if not owner_matches(parts, actor):
                raise NotFound("private source is outside this project")
            file_row = await store.lookup("attachments", parts[2])
            if not file_row or not file_row["ready"] or file_row["target"] != "projects" or file_row["target_id"] != project_id:
                raise NotFound("private source is outside this project")
        existing = await system.repos.subscriptions.current_versions(actor.scope_id, [normalized])
        if existing:
            await dialogue.source_version(actor, normalized)
        elif not dialogue.may_import(actor, Path(normalized)):
            raise NotFound("source is outside the import catalog")
        return await dialogue.source_view(actor, await store.add_source(actor, project_id, normalized))

    @router.delete("/projects/{project_id}/sources/{source_id}")
    async def unbind(project_id: str, source_id: str, request: Request):
        await store.remove_source(_actor(request), project_id, source_id)
        return {"id": source_id, "available": False}

    @router.get("/conversations/dara")
    async def dara(request: Request):
        actor = _actor(request)
        row = await dialogue.dara(actor)
        await dialogue.refresh(actor, row)
        return _conversation(row) | {"new_reminders": await store.unseen(actor, row["id"])}

    @router.post("/conversations", status_code=201)
    async def create(payload: ConversationIn, request: Request):
        row = await store.create("conversations", _actor(request), payload.model_dump() |
                                 {"kind": "project" if payload.project_id else "ordinary"}, system.clock())
        return _conversation(row)

    @router.get("/conversations")
    async def conversations(request: Request, before: str | None = Query(None, max_length=128),
                            project_id: str | None = Query(None, max_length=80), archived: bool = False,
                            limit: int = Query(50, ge=1, le=100)):
        actor = _actor(request)
        where = {"archived": archived}
        if project_id is not None:
            await store.get("projects", project_id, actor)
            where["project_id"] = project_id
        rows = await store.listing("conversations", actor, before=_list_cursor(before), limit=limit + 1, **where)
        return _list_view(rows, limit)

    @router.get("/conversations/{cid}")
    async def get_conversation(cid: str, request: Request):
        return _conversation(await store.get("conversations", cid, _actor(request)))

    @router.patch("/conversations/{cid}")
    async def archive(cid: str, payload: ConversationPatch, request: Request):
        return _conversation(await store.mark(_actor(request), cid, archived=payload.archived))

    @router.post("/conversations/{cid}/clear")
    async def clear(cid: str, request: Request):
        await store.mark(_actor(request), cid, clear=True)
        return {"cleared": True}

    @router.get("/conversations/{cid}/messages")
    async def messages(cid: str, request: Request, before: str | None = Query(None, max_length=128),
                       after: str | None = Query(None, max_length=128), limit: int = Query(25, ge=1, le=100)):
        if before is not None and after is not None:
            raise InvalidRequest("choose before or after")
        actor = _actor(request)
        conv = await store.get("conversations", cid, actor)
        position, revision = namespace(actor, cid, "before"), namespace(actor, cid, "after")
        previous = cursor.decode(position, before) if before is not None else None
        changed = cursor.decode(revision, after) if after is not None else None
        await dialogue.refresh(actor, conv)
        conv, rows = await store.page(actor, cid, before=previous, after=changed, limit=limit)
        more = len(rows) > limit
        rows = rows[:limit]
        ordered = rows if after is not None else list(reversed(rows))
        items = [item for row in ordered for item in await dialogue.render(actor, conv, row)]
        fresh = await store.get("conversations", cid, actor)
        reset = (changed is not None and changed < fresh["cleared"]) or fresh["cleared"] > conv["cleared"]
        if reset:
            items = []
        newest = (rows[-1]["revision"] if more and rows and after is not None else conv["sequence"])
        return {"items": items, "after": None if reset else cursor.encode(revision, newest),
                "before": cursor.encode(position, rows[-1]["position"]) if after is None and more else None,
                "has_more": more, "reset": reset}

    @router.get("/conversations/{cid}/search")
    async def search(cid: str, request: Request, q: str = Query(min_length=1, max_length=160),
                     before: str | None = Query(None, max_length=128), limit: int = Query(25, ge=1, le=50)):
        actor = _actor(request)
        if not q.strip():
            raise InvalidRequest("search text is empty")
        key = namespace(actor, cid, "search:" + dialogue_key(cid, q, "query"))
        older = cursor.decode(key, before) if before is not None else None
        conv, rows = await store.search(actor, cid, q.strip(), before=older, limit=limit+1)
        items = []
        for row in rows[:limit]:
            user, reply = await dialogue.render(actor, conv, row)
            items.append({"user": user, "reply": reply})
        return {"items": items, "before": cursor.encode(key, rows[limit-1]["position"]) if len(rows) > limit else None}

    @router.post("/conversations/{cid}/messages", status_code=202)
    async def send(cid: str, payload: MessageIn, request: Request,
                   key: str | None = Header(None, alias="Idempotency-Key")):
        actor = _actor(request)
        entry = await dialogue.submit(actor, cid, _idempotency(key), payload.text, payload.mode,
                                      payload.source_ids, payload.reply_to, skills=payload.skills,
                                      attachment_ids=payload.attachment_ids)
        response = _submission(entry)
        phrase = payload.text.strip().rstrip("。！!").casefold()
        unfollow = next((prefix for prefix in ("不再关注", "取消关注") if phrase.startswith(prefix)), None)
        if unfollow:
            conv = await store.get("conversations", cid, actor)
            if conv["kind"] != "ordinary":
                metric = phrase.removeprefix(unfollow).strip(" ：:「」“”")
                choices = await watches(system, actor, metric, project_id=conv["project_id"])
                response["watch_choices"] = choices
                if metric and len(choices) == 1:
                    try:
                        response["proposal"] = await proposal(actor, cid, ProposalIn(
                            subscription_id=choices[0]["id"], operation="revoke"))
                    except NotFound:
                        response["watch_choices"] = []
        if phrase in {"别推了", "暂停提醒", "pause this reminder"} and payload.reply_to:
            conv = await store.get("conversations", cid, actor)
            try:
                parent = await dialogue.parent(actor, conv, payload.reply_to)
                if parent["kind"] == "notice":
                    sub = await dialogue.inbox_owner(actor, parent["key"])
                    response["proposal"] = await proposal(actor, cid, ProposalIn(subscription_id=sub.id, operation="pause"))
            except NotFound:
                pass  # The accepted turn keeps its ID when a reminder is removed concurrently.
        return response

    @router.post("/conversations/{cid}/messages/{message_id}/retry", status_code=202)
    async def retry(cid: str, message_id: str, request: Request,
                    key: str | None = Header(None, alias="Idempotency-Key")):
        actor = _actor(request)
        key = _idempotency(key)
        conv = await store.get("conversations", cid, actor)
        row = await dialogue.parent(actor, conv, message_id)
        if row["kind"] != "turn":
            raise NotFound("message not found")
        prior_run = row["body"].get("retry_keys", {}).get(key)
        if prior_run:
            return _submission(row | {"task_id": prior_run})
        if not await dialogue.permitted(actor, conv, row["body"], current=True):
            raise InvalidTransition("the input version changed; submit a new message using the current project sources")
        task = await dialogue.prepare(actor, conv, "dialogue:retry:" + dialogue_key(cid, row["id"], key), row["body"])
        return _submission(await store.retry(actor, cid, row["id"], key, task))

    @router.get("/conversations/{cid}/messages/{message_id}/artifacts")
    async def artifacts(cid: str, message_id: str, request: Request):
        actor = _actor(request)
        conv = await store.get("conversations", cid, actor)
        return {"items": await dialogue.published_artifacts(actor, conv, message_id)}

    @router.put("/conversations/{cid}/browse")
    async def browse(cid: str, payload: BrowseIn, request: Request):
        actor = _actor(request)
        await store.mark(actor, cid, seen=cursor.decode(namespace(actor, cid, "after"), payload.cursor))
        return {"new_reminders": await store.unseen(actor, cid)}

    async def reminder(actor, cid, mid):
        conv = await store.get("conversations", cid, actor)
        row = await dialogue.parent(actor, conv, mid)
        if row["kind"] != "notice":
            raise NotFound("reminder not found")
        return row["key"]

    @router.get("/conversations/{cid}/reminders/{mid}")
    async def detail(cid: str, mid: str, request: Request):
        actor = _actor(request)
        item = await reminder(actor, cid, mid)
        result = await system.delivery.read(actor.scope_id, item, explicit=True)
        current = result.get("status") if item.startswith("transform_failure_") else (
            await system.repos.delivery.get(actor.scope_id, item)).status
        if current == "pending":
            try:
                await system.delivery.acknowledge(actor.scope_id, item, "read", None, label_source=None)
            except InvalidTransition:
                pass  # Another device acknowledged the same item.
        sub = await dialogue.inbox_subscription(actor, item)
        task_id = (result["task_id"] if item.startswith("transform_failure_") else
                   (await system.repos.delivery.get(actor.scope_id, item)).task_id)
        decision = next((row for row in await system.repos.subscriptions.decisions(actor.scope_id, sub.id)
                         if row.task_id == task_id), FeedbackState())
        return result | {"feedback": decision.feedback()}

    @router.post("/conversations/{cid}/reminders/{mid}/feedback")
    async def feedback(cid: str, mid: str, payload: Ack, request: Request):
        actor = _actor(request)
        item = await reminder(actor, cid, mid)
        label, source = payload.label, "explicit"
        if label is None and not payload.clear_feedback:
            label, source = {"read": (None, None), "handled": ("useful", "behavior"),
                             "ignored": ("not_useful", "behavior")}[payload.status]
        return await system.delivery.acknowledge(actor.scope_id, item, payload.status, label,
            label_source=source, **payload.model_dump(exclude={"status","label"}))

    @router.post("/conversations/{cid}/actions")
    async def propose(cid: str, payload: ProposalIn, request: Request):
        return await proposal(_actor(request), cid, payload)

    @router.post("/conversations/{cid}/actions/confirm")
    async def confirm(cid: str, payload: ConfirmationIn, request: Request):
        actor = _actor(request)
        await store.get("conversations", cid, actor)
        action_id, data = confirmed(actor, cid, payload.token)
        sub = await dialogue.subscription_owner(actor, data["subscription_id"])
        if data["operation"] == "revoke":
            if sub.status != "revoked":
                await dialogue.subscription_access(sub, actor)
            revoked = await system.tasks.revoke_subscription(actor.scope_id, sub.id,
                expected_version=data["expected_version"], owner_id=actor.actor_id)
            return {"subscription_id": revoked.id, "status": revoked.status, "version": revoked.version}
        await dialogue.subscription_access(sub, actor)
        if sub.status == "revoked":
            raise NotFound("subscription not found")
        if data["operation"] == "preferences":
            changes = preference_changes(Preferences.model_validate(data["changes"]))
            return await system.repos.subscriptions.preferences(actor.scope_id, sub.id, changes, system.clock(),
                expected_version=data["expected_version"], confirmation_id=action_id)
        if sub.version != data["expected_version"]:
            raise InvalidTransition("subscription version changed")
        pause = data["operation"] == "pause"
        await system.repos.events.set_pause(f"subscription:{sub.id}", pause, system.clock(),
            expected_revision=data["expected_pause_revision"], action_id=action_id,
            owner=actor, subscription_version=data["expected_version"])
        return {"subscription_id": sub.id, "paused": pause}

    from .dialogue_personal import routes as personal_routes

    router.include_router(personal_routes(system))
    return router


def dialogue_key(cid, message_id, key):
    from ..dialogue import digest
    return digest([cid, message_id, key])
