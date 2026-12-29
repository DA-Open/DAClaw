"""HTTP contract for owner-authenticated conversations and projects."""
import base64
import binascii
from datetime import datetime, timedelta
from hashlib import sha256
import hmac
import json
from pathlib import Path
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from ..workspace_waits import message_receipt

from ..contracts import FeedbackState, InvalidRequest, InvalidTransition, NotFound, canonical_json
from ..dialogue import MODES, message_ids
from ..dialogue_presentation import share_text
from ..dialogue_recovery import enabled as recovery_enabled, recovery_view
from ..dialogue_skills import Skill, catalog
from .inbox_cursor import InboxCursor
from .proactive import Ack, Preferences, preference_changes
from ..personal.dialogue_profile import watches


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


TableRevisions = Annotated[dict[Annotated[str, Field(min_length=1, max_length=160)],
                                Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]], Field(max_length=12)]


class ProjectIn(_Input):
    name: str = Field(min_length=1, max_length=100)


class SourceIn(_Input):
    path: str = Field(min_length=1, max_length=2048)


class ConversationIn(_Input):
    title: str = Field(default="新对话", min_length=1, max_length=120)
    project_id: str | None = Field(default=None, max_length=64)


class ConversationPatch(_Input):
    archived: bool | None = None
    title: str | None = Field(None, max_length=120)

    @field_validator("title")
    @classmethod
    def clean_title(cls, value):
        if value is None:
            return None
        title = value.strip()
        if not title or not title.isprintable():
            raise ValueError("请输入有效的对话名称。")
        return title

    @model_validator(mode="after")
    def one_change(self):
        if self.model_fields_set not in ({"archived"}, {"title"}) or (self.archived is None and self.title is None):
            raise ValueError("set either archived or title")
        return self


class ConversationUnread(_Input):
    unread: bool = Field(strict=True)


class ConversationProject(_Input):
    project_id: str | None = Field(min_length=1, max_length=64)


class MessageIn(_Input):
    text: str = Field(min_length=1, max_length=8000)
    reply_to: str | None = Field(default=None, max_length=80)
    mode: Literal["text", "analysis", "transform"] = "text"
    skills: list[Skill] | None = Field(default=None, max_length=4)
    analysis_output: Literal["markdown"] | None = None
    attachment_ids: list[str] = Field(default_factory=list, max_length=12)
    source_ids: list[str] = Field(default_factory=list, max_length=12)
    expected_revisions: TableRevisions | None = None
    workspace_evidence_id: str | None = Field(default=None, pattern=r"^evidence_[a-f0-9]{32}$")
    workspace_binding_id: str | None = Field(default=None, pattern=r"^workspace_[a-f0-9]{32}$")
    workspace_snapshot_id: str | None = Field(default=None, pattern=r"^snapshot_[a-f0-9]{32}$")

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

    @model_validator(mode="after")
    def evidence_turn(self):
        if self.analysis_output and (self.mode != "analysis" or "charts" in (self.skills or ())):
            raise ValueError("Markdown output requires analysis mode without chart rendering")
        workspace_inputs = (self.workspace_evidence_id, self.workspace_binding_id, self.workspace_snapshot_id)
        if any(workspace_inputs) and (
            self.mode != "text" or self.reply_to or self.source_ids or self.attachment_ids or self.skills is not None
            or self.expected_revisions is not None or sum(value is not None for value in workspace_inputs) != 1
        ):
            raise ValueError("workspace evidence requires a standalone project text message")
        return self


class BrowseIn(_Input):
    cursor: str = Field(max_length=128)


class ReactionIn(_Input):
    emoji: Literal[
        "💗", "👍", "👎", "‼️", "😂", "✅", "😊", "😁", "🤣", "🥰", "🤔", "🧐", "😮",
        "😅", "😢", "🥹", "😎", "🙃", "👏", "🙌", "🙏", "👌", "🤝", "💪", "👀", "🔥",
        "🎉", "⭐", "💡", "❓", "❤️",
    ] | None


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
    if row.get("kind") == "dara":
        hidden.add("unread")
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
    if entry["body"].get("workspace_wait"):
        return message_receipt(entry)
    user, assistant = message_ids(entry)
    return {"message_id": user, "reply_id": assistant, "task_id": entry["task_id"],
            "events_url": "/tasks/" + entry["task_id"] + "/events"}


def routes(system):
    router = APIRouter()
    dialogue, store = system.dialogue, system.dialogue.store
    local_devices = getattr(system, "local_devices", None)
    workspace_evidence = getattr(dialogue, "workspace_evidence", None)
    workspace_waits = getattr(dialogue, "workspace_waits", None)
    workspace_pages = getattr(dialogue, "workspace_pages", None)
    from . import dialogue_attachments
    router.include_router(dialogue_attachments.routes(system))
    from . import workbook_formulas
    router.include_router(workbook_formulas.routes(dialogue))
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
        result = {"items": catalog(system.policy, _actor(request), MODES, vision_available=await dialogue.vision_available(_actor(request))),
                  "max_table_inputs": dialogue.max_table_inputs}
        result["project_rename"] = 1
        result["ranked_preview"] = 1
        result["personal_advice"] = 1
        if getattr(system, "feishu_bots", None) is not None and getattr(system, "dispatcher", None) is not None:
            result["feishu_chat_sends"] = 1
        desktop_browser = request.scope.get("dara.desktop_browser", False)
        if dialogue.transform.versions is not None:
            result["foreground_tables"] = {"uploads": 1, "versions": 1}
            result["table_input_revisions"] = 1
        if workbook_formulas.enabled(dialogue):
            result["workbook_formulas"] = 1
        if not desktop_browser and local_devices is not None and local_devices.enabled(_actor(request)):
            result["workspace_management"] = 1
            bridge = getattr(request.app.state, "local_device_bridge", None)
            if bridge is not None and bridge(request):
                result["local_device_bridge"] = 1
            session = getattr(request.app.state, "local_session_available", None)
            if session is not None and session(request):
                result["local_session"] = 1
            folders = getattr(request.app.state, "local_folder_projects_available", None)
            if folders is not None and folders(request):
                result["local_folder_projects"] = 1
            tree = getattr(request.app.state, "local_folder_tree_available", None)
            if tree is not None and tree(request):
                result["local_folder_tree"] = 1
            discovery = getattr(request.app.state, "local_folder_discovery_available", None)
            if discovery is not None and discovery(request):
                result["local_folder_discovery"] = 1
        if not desktop_browser and workspace_evidence is not None and workspace_evidence.enabled(_actor(request)):
            result["workspace_evidence"] = 1
        if not desktop_browser and workspace_waits is not None and workspace_waits.enabled(_actor(request)):
            result["workspace_wait"] = 1
        if not desktop_browser and workspace_pages is not None and workspace_pages.enabled(_actor(request)):
            result["workspace_pages"] = 1
            if workspace_pages.multi_enabled(_actor(request)):
                result["workspace_multi_source"] = 1
        device_exports = getattr(dialogue, "device_exports", None)
        if not desktop_browser and device_exports is not None and device_exports.enabled(_actor(request)):
            result["device_export"] = 1
            if device_exports.revisions_enabled(_actor(request)):
                result["device_revision"] = 1
        table_syncs = getattr(dialogue, "table_syncs", None)
        if not desktop_browser and table_syncs is not None and table_syncs.enabled(_actor(request)):
            result["table_sync"] = 1
        fixed_jobs = getattr(dialogue, "fixed_jobs", None)
        if not desktop_browser and fixed_jobs is not None and fixed_jobs.enabled(_actor(request)):
            result["device_fixed_jobs"] = 1
        if recovery_enabled(dialogue, _actor(request)):
            result["dialogue_recovery"] = 1
            if getattr(system.config, "project_report_updates", False):
                result["project_report_updates"] = 1
        from ..order_refunds import enabled as order_refunds_enabled

        if order_refunds_enabled(dialogue, _actor(request)):
            result["order_refund_reconciliation"] = 1
        return result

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

    @router.patch("/projects/{project_id}")
    async def rename_project(project_id: str, payload: ProjectIn, request: Request):
        name = payload.name.strip()
        if not name or not name.isprintable():
            raise InvalidRequest("请输入有效的项目名称。")
        return _conversation(await store.rename_project(project_id, _actor(request), name))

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

    @router.put("/foreground/projects/{project_id}/sources/{source_id}/versions", status_code=202)
    async def foreground_version(project_id: str, source_id: str, request: Request,
                                 key: str | None = Header(None, alias="Idempotency-Key"),
                                 expected_revision: str | None = Header(None, alias="Expected-Revision")):
        from ..project_versions import publish_foreground_version

        if not expected_revision or not re.fullmatch(r"[1-9][0-9]{0,18}", expected_revision):
            raise InvalidRequest("Expected-Revision must be the positive revision from the project source")
        actor = _actor(request)
        receipt, event = await publish_foreground_version(
            dialogue, actor, project_id, source_id, _idempotency(key), int(expected_revision), request.stream(),
        )
        if event is not None:
            await system.proactive.on_event(event)
        return receipt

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
            await dialogue.source_version(actor, normalized, foreground=bool(parts), rebinding_project=project_id if parts else None)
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
    async def update_conversation(cid: str, payload: ConversationPatch, request: Request):
        return _conversation(await store.mark(_actor(request), cid, archived=payload.archived, title=payload.title,
                                               workspace_waits=workspace_waits))

    @router.put("/conversations/{cid}/unread")
    async def set_conversation_unread(cid: str, payload: ConversationUnread, request: Request):
        return _conversation(await store.mark(_actor(request), cid, unread=payload.unread))

    @router.put("/conversations/{cid}/project")
    async def move_conversation(cid: str, payload: ConversationProject, request: Request):
        return _conversation(await store.move_conversation(_actor(request), cid, payload.project_id,
                                                            workspace_waits=workspace_waits))

    @router.post("/conversations/{cid}/clear")
    async def clear(cid: str, request: Request):
        actor = _actor(request)
        await store.mark(actor, cid, clear=True, clear_at=dialogue.clock())
        dialogue.preference_compactor.prune(actor)
        return {"cleared": True}

    @router.get("/conversations/{cid}/messages")
    async def messages(cid: str, request: Request, before: str | None = Query(None, max_length=128),
                       after: str | None = Query(None, max_length=128), around: str | None = Query(None, max_length=128),
                       limit: int = Query(25, ge=1, le=100)):
        if sum(value is not None for value in (before, after, around)) > 1:
            raise InvalidRequest("choose before, after or around")
        actor = _actor(request)
        conv = await store.get("conversations", cid, actor)
        position, revision = namespace(actor, cid, "before"), namespace(actor, cid, "after")
        previous = cursor.decode(position, before) if before is not None else None
        changed = cursor.decode(revision, after) if after is not None else None
        if around is not None:
            from ..storage.dialogue import SCHEDULED_NOTICE_PREFIX
            try:
                await dialogue.refresh(actor, conv, scheduled_anchor=around if around.startswith(SCHEDULED_NOTICE_PREFIX) else None)
                conv, rows, more = await store.around(actor, cid, around.partition(":")[0], limit=limit)
                await dialogue.parent(actor, conv, around)
                items = [item for row in rows for item in await dialogue.render(actor, conv, row)]
                fresh = await store.get("conversations", cid, actor)
                if fresh["cleared"] > conv["cleared"] or any(
                    item["id"] == around and item.get("status") == "unavailable" for item in items
                ):
                    raise NotFound("message unavailable")
                return {"items": items, "after": cursor.encode(revision, conv["sequence"]),
                        "before": cursor.encode(position, rows[0]["position"]) if more else None,
                        "anchor_id": around, "has_more": more, "reset": False}
            except NotFound:
                raise NotFound("这条消息已清除、删除或不再可访问。") from None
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

    @router.get("/conversations/{cid}/export")
    async def export_conversation(cid: str, request: Request):
        actor = _actor(request)
        conv = await store.get("conversations", cid, actor)
        if conv["kind"] == "dara":
            raise InvalidRequest("请从普通对话导出最近消息。")
        await dialogue.refresh(actor, conv)
        conv, rows = await store.page(actor, cid, limit=25)
        sections = []
        for row in reversed(rows[:25]):
            if row["kind"] != "turn" or row["body"].get("workspace_snapshot_id"):
                continue
            question, answer = await dialogue.render(actor, conv, row)
            if answer["status"] == "unavailable":
                continue
            if question.get("text"):
                sections.append("## 我\n\n" + share_text(question["text"]))
            if answer.get("text"):
                suffix = "\n\n_该条回复为正文节选。_" if answer.get("preview_truncated") else ""
                sections.append("## DaraOS\n\n" + share_text(answer["text"]) + suffix)
        await store.get("conversations", cid, actor)
        if not sections:
            raise InvalidRequest("这条对话暂时没有可导出的可见正文。")
        title = share_text(" ".join(conv["title"].splitlines())).strip() or "DaraOS 对话"
        description = "最近 25 条可见消息的正文。完整产物、附件、提醒和运行记录未导出。"
        value = f"# {title}\n\n{description}\n\n" + "\n\n".join(sections[-25:]) + "\n"
        return Response(value, media_type="text/markdown", headers={
            "Cache-Control": "no-store", "Content-Disposition": 'attachment; filename="dara-recent.md"',
            "X-Content-Type-Options": "nosniff",
        })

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
                   key: str | None = Header(None, alias="Idempotency-Key"), include_input_revisions: bool = False):
        actor = _actor(request)
        key = _idempotency(key)
        if request.scope.get("dara.desktop_browser") and (
            payload.workspace_binding_id or payload.workspace_snapshot_id or payload.workspace_evidence_id
        ):
            raise NotFound("local workspace submission requires the desktop")
        if payload.workspace_binding_id:
            if workspace_waits is None:
                raise NotFound("local workspace questions are unavailable")
            return _submission(await workspace_waits.begin(actor, cid, key, payload.text, payload.workspace_binding_id))
        if payload.workspace_snapshot_id:
            if workspace_pages is None or not workspace_pages.enabled(actor):
                raise NotFound("workspace snapshots are unavailable")
            return _submission(await dialogue.submit(actor, cid, key, payload.text, "text", [], None,
                                                      workspace_snapshot_id=payload.workspace_snapshot_id))
        if payload.workspace_evidence_id:
            if workspace_evidence is None or not workspace_evidence.enabled(actor):
                raise NotFound("workspace evidence is unavailable")
            entry = await dialogue.submit(actor, cid, key, payload.text, "text", [], None,
                                          workspace_evidence_id=payload.workspace_evidence_id)
            return _submission(entry)
        target, auto_report = payload.reply_to, False
        if payload.mode == "text" and not (payload.source_ids or payload.attachment_ids or payload.skills):
            from ..data_workflows import analysis_intent

            intent = analysis_intent(payload.text)
            if intent == "choose" and target is None:
                if payload.expected_revisions is not None:
                    raise InvalidRequest("请先选择要重新分析的历史任务。")
                choices = await dialogue.workflows.reuse_candidates(actor, cid, include_revisions=include_input_revisions)
                return {"reuse_candidates": choices, "message": (
                    "请选择要重新分析的历史任务。" if choices else "暂无可复用的分析，请选择当前可读的表格。")}
            if intent == "reuse" or (intent == "choose" and target is not None):
                reused = await dialogue.workflows.reuse(
                    actor, cid, key, payload.text, target, explicit=intent == "choose",
                    expected_revisions=payload.expected_revisions,
                )
                if reused:
                    return _submission(reused) | {"workflow_id": reused["task_id"]}
            if intent == "report" and target is None:
                target = await dialogue.workflows.report_reference(actor, cid, key)
                auto_report = target is not None
        # Explicit text/skill choices retain their contract. An unqualified
        # message may use only tables the caller actually attached or selected.
        mode = payload.mode
        if "mode" not in payload.model_fields_set and payload.skills is None and (payload.source_ids or payload.attachment_ids):
            mode = None
        entry = await dialogue.submit(actor, cid, key, payload.text, mode,
                                      payload.source_ids, target, skills=payload.skills,
                                      analysis_output=payload.analysis_output,
                                      attachment_ids=payload.attachment_ids, auto_report=auto_report,
                                      expected_revisions=payload.expected_revisions)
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
                if parent["kind"] == "notice" and not parent["key"].startswith(("webchange_", "scheduledrun_")):
                    sub = await dialogue.inbox_owner(actor, parent["key"])
                    response["proposal"] = await proposal(actor, cid, ProposalIn(subscription_id=sub.id, operation="pause"))
            except NotFound:
                pass  # The accepted turn keeps its ID when a reminder is removed concurrently.
        return response

    if workspace_waits is not None and workspace_waits.configured():
        @router.get("/conversations/{cid}/workspace-waits/{wait_id}")
        async def get_workspace_wait(cid: str, wait_id: str, request: Request):
            return _submission(await workspace_waits.get(_actor(request), cid, wait_id))

        @router.delete("/conversations/{cid}/workspace-waits/{wait_id}")
        async def cancel_workspace_wait(cid: str, wait_id: str, request: Request):
            return _submission(await workspace_waits.get(_actor(request), cid, wait_id, cancel=True))

    if any(flags.dialogue_recovery for flags in system.policy.features.values()):
        @router.get("/conversations/{cid}/messages/{message_id}/recovery")
        async def operation_recovery(cid: str, message_id: str, request: Request, response: Response,
                                     device_operation_id: str | None = Query(default=None, pattern=r"^export_[a-f0-9]{32}$")):
            view = await recovery_view(dialogue, _actor(request), cid, message_id, device_operation_id=device_operation_id)
            response.headers["Cache-Control"] = "no-store"
            stage = view["workflow"]["transform"] if view.get("workflow") else view
            if (getattr(system.config, "project_report_updates", False) and view["output"]["verified"]
                    and view["output"]["available"]
                    and any(item["source_id"] and not item["source_id"].startswith("att_") for item in stage["inputs"])):
                view["report_updates_available"] = True
            return view

    @router.post("/conversations/{cid}/messages/{message_id}/retry", status_code=202)
    async def retry(cid: str, message_id: str, request: Request,
                    key: str | None = Header(None, alias="Idempotency-Key")):
        actor = _actor(request)
        key = _idempotency(key)
        conv = await store.get("conversations", cid, actor)
        row = await dialogue.parent(actor, conv, message_id)
        if any(row["body"].get(field) for field in ("workspace_wait", "workspace_snapshot_id", "fixed_job")):
            raise InvalidTransition("send a new local workspace question")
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
    async def artifacts(cid: str, message_id: str, request: Request,
                        evidence: Literal["summary", "details"] | None = None):
        actor = _actor(request)
        conv = await store.get("conversations", cid, actor)
        return await dialogue.published_artifacts(actor, conv, message_id, evidence_view=evidence)

    @router.get("/conversations/{cid}/messages/{message_id}/artifacts/{artifact_id}/view")
    async def artifact_view(cid: str, message_id: str, artifact_id: str, request: Request):
        actor = _actor(request)
        conv = await store.get("conversations", cid, actor)
        value, media_type = await dialogue.artifact_view(actor, conv, message_id, artifact_id)
        return Response(value, media_type=media_type, headers={
            "Cache-Control": "no-store",
            "Content-Disposition": "attachment",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff",
            "X-Content-Hash": "sha256:" + sha256(value.encode()).hexdigest(),
        })

    @router.put("/conversations/{cid}/messages/{message_id}/reaction")
    async def reaction(cid: str, message_id: str, payload: ReactionIn, request: Request):
        return await dialogue.reaction(_actor(request), cid, message_id, payload.emoji)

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
        from ..storage.dialogue import SCHEDULED_NOTICE_PREFIX
        if item.startswith(SCHEDULED_NOTICE_PREFIX):
            from ..tasks.scheduled_tasks import notice_projection
            notice = notice_projection(await dialogue.scheduled_tasks.get_notice(actor, item))
            return notice | {"decision": {"summary": notice["summary"]}}
        if item.startswith("webchange_"):
            change = await system.web_watches.get_change(actor, item)
            return {"kind": "web_change", "url": change["url"], "decision": {"summary": change["summary"]}}
        result = await system.delivery.read(actor.scope_id, item, explicit=True)
        failure = item.startswith("transform_failure_")
        inbox = None if failure else await system.repos.delivery.get(actor.scope_id, item)
        task_id = inbox.task_id if inbox else result["task_id"]
        current = inbox.status if inbox else result.get("status")
        if current == "pending":
            try:
                await system.delivery.acknowledge(actor.scope_id, item, "read", None, label_source=None)
                current = "read"
            except InvalidTransition:
                # Another device may have already handled or ignored the reminder.
                if failure:
                    result = await system.delivery.read(actor.scope_id, item, explicit=True)
                    current = result.get("status")
                else:
                    current = (await system.repos.delivery.get(actor.scope_id, item)).status
        sub = await dialogue.inbox_subscription(actor, item)
        decision = next((row for row in await system.repos.subscriptions.decisions(actor.scope_id, sub.id)
                         if row.task_id == task_id), FeedbackState())
        return result | {"status": current, "feedback": decision.feedback()}

    @router.post("/conversations/{cid}/reminders/{mid}/feedback")
    async def feedback(cid: str, mid: str, payload: Ack, request: Request):
        actor = _actor(request)
        item = await reminder(actor, cid, mid)
        from ..storage.dialogue import SCHEDULED_NOTICE_PREFIX
        if item.startswith(SCHEDULED_NOTICE_PREFIX):
            raise InvalidTransition("在定时任务中管理这条提醒。")
        if item.startswith("webchange_"):
            raise InvalidTransition("网页提醒可在关注页管理。")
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
