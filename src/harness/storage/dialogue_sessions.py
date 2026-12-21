"""Small SQL and memory transaction primitives for the dialogue repository."""
from contextlib import asynccontextmanager
from copy import deepcopy

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError

from ..contracts import ActionStatus, HarnessError, InvalidTransition, MemoryKind, MemoryStatus, NotFound, Subscription, TaskStatus
from .memory_store import is_current
from ..workspace_evidence import consumed_evidence, consumed_evidence_matches
from ..workspace_pages import claimed_snapshot_reference, consumed_snapshot, snapshot_matches
from ..workspace_waits import WAIT_ENTRY, WAITING_LOCAL
from . import schema

_NAMES = ("projects", "sources", "conversations", "entries", "runs")
_TABLES = dict(zip(_NAMES, schema.dialogue_tables))
_TABLES["workflows"] = schema.dialogue_data_workflows
_NAMES = (*_NAMES, "workflows")
_TABLES["attachments"] = schema.dialogue_attachments
_NAMES = (*_NAMES, "attachments")
_TABLES.update(web_rules=schema.web_watch_rules, web_changes=schema.web_watch_changes)
_TABLES.update(scheduled_rules=schema.scheduled_task_rules, scheduled_runs=schema.scheduled_task_runs)
_TABLES.update(research_runs=schema.research_runs, research_run_exports=schema.research_run_exports)
_TABLES["research_evaluation_runs"] = schema.research_evaluation_runs
_TABLES["research_formal_evaluation_runs"] = schema.research_formal_evaluation_runs
_TABLES["version_receipts"] = schema.dataset_version_receipts
_TABLES.update(local_devices=schema.local_devices, device_pairings=schema.device_pairings,
               workspace_bindings=schema.workspace_bindings, workspace_evidence=schema.workspace_evidence)
_TABLES["device_table_syncs"] = schema.device_table_syncs
_TABLES.update(workspace_snapshots=schema.workspace_snapshots, workspace_sealed_artifacts=schema.workspace_sealed_artifacts)
_TABLES["device_exports"] = schema.device_exports
_TABLES.update(local_folder_projects=schema.local_folder_projects,
               local_folder_open_receipts=schema.local_folder_open_receipts, project_methods=schema.dialogue_project_methods)
_TABLES["report_input_updates"] = schema.dialogue_report_input_updates
_TABLES["feishu_chat_sends"] = schema.dialogue_feishu_sends
_TABLES.update(feishu_inbound=schema.dialogue_feishu_inbound, feishu_sockets=schema.dialogue_feishu_sockets)
_NAMES = (*_NAMES, "web_rules", "web_changes", "scheduled_rules", "scheduled_runs", "research_runs", "research_run_exports",
          "research_evaluation_runs", "research_formal_evaluation_runs",
          "version_receipts", "local_devices", "device_pairings", "workspace_bindings", "workspace_evidence", "device_table_syncs",
          "workspace_snapshots", "workspace_sealed_artifacts", "device_exports", "local_folder_projects",
          "local_folder_open_receipts", "project_methods", "report_input_updates", "feishu_chat_sends",
          "feishu_inbound", "feishu_sockets")
_KEY = {name: "task_id" if name == "runs" else "id" for name in _NAMES}
_TERMINAL = ("succeeded", "failed", "cancelled")
_RESOURCE_FIELDS = ("sources", "selected", "attachments", "images", "notices", "personal_refs", "workspace_evidence_id",
                    "workspace_snapshot_id")


class DeletionBusy(InvalidTransition):
    """A worker holds one of the rows to cancel. Retry after releasing the owner locks."""


async def pg_baseline_task(conn, scope, ref):
    from ..delivery.service import source_task_id

    if ref.startswith("memory:"):
        table = schema.memories
        source = await conn.scalar(sa.select(table.c.source_ref).where(
            table.c.scope_id == scope, table.c.id == ref[7:].split("@", 1)[0]))
        return source_task_id(source) if source and source.startswith("task:") else None
    if ref.startswith("art_"):
        table = schema.artifacts
        return await conn.scalar(sa.select(table.c.task_id).where(table.c.scope_id == scope, table.c.id == ref))
    return None


def memory_baseline_task(store, scope, ref):
    from ..delivery.service import source_task_id

    if ref.startswith("memory:"):
        row = store.memories.get(ref[7:].split("@", 1)[0])
        if row and row.scope_id == scope and row.source_ref.startswith("task:"):
            return source_task_id(row.source_ref)
    if ref.startswith("art_"):
        row = store.artifacts.get(ref)
        if row and row.scope_id == scope:
            return row.task_id
    return None


async def pg_check_baseline_live(conn, sub):
    if not sub.baseline_ref:
        return
    task_id = await pg_baseline_task(conn, sub.scope_id, sub.baseline_ref)
    runs, entries, conv = (_TABLES[name] for name in ("runs", "entries", "conversations"))
    row = (await conn.execute(sa.select(entries.c.position, entries.c.task_id, conv.c.cleared, conv.c.deleted_at,
                                        conv.c.scope_id, conv.c.actor_id).select_from(
        runs.join(entries, runs.c.entry_id == entries.c.id).join(conv, entries.c.conversation_id == conv.c.id)
    ).where(runs.c.task_id == task_id).with_for_update(read=True, of=conv))).first() if task_id else None
    if row and (row.deleted_at is not None or row.position <= row.cleared or row.task_id != task_id
                or (row.scope_id, row.actor_id) != (sub.scope_id, sub.owner_id)):
        raise NotFound("subscription baseline is unavailable")


def memory_check_baseline_live(store, sub):
    if sub.baseline_ref:
        task_id = memory_baseline_task(store, sub.scope_id, sub.baseline_ref)
        rows = store.dialogue.rows
        run = rows["runs"].get(task_id)
        if run:
            entry = rows["entries"][run["entry_id"]]
            conv = rows["conversations"][entry["conversation_id"]]
            if (conv["deleted_at"] is not None or entry["position"] <= conv["cleared"] or entry["task_id"] != task_id
                    or (conv["scope_id"], conv["actor_id"]) != (sub.scope_id, sub.owner_id)):
                raise NotFound("subscription baseline is unavailable")


class _Owned:
    async def owned(self, table, key, actor, *, lock=False, include_deleted=False):
        row = await self.get(table, key, lock=lock)
        return self.require_owner(row, actor, include_deleted=include_deleted)

    @staticmethod
    def require_owner(row, actor, *, include_deleted=False):
        if (not row or (row["scope_id"], row["actor_id"]) != (actor.scope_id, actor.actor_id)
                or (row.get("deleted_at") and not include_deleted)):
            raise NotFound("conversation or project not found")
        return row


class _Pg(_Owned):
    async def remove_research_exports(self, run_id):
        table = schema.research_run_exports
        await self.conn.execute(table.delete().where(table.c.run_id == run_id))

    async def remove_web_watch(self, rule_id):
        table = schema.web_watch_rules
        await self.conn.execute(table.delete().where(table.c.id == rule_id))

    async def clear_expired_workspace_evidence(self, now):
        table = schema.workspace_evidence
        expired = (sa.select(table.c.id).where(table.c.content_expires_at <= now)
                   .order_by(table.c.content_expires_at).limit(100).with_for_update(skip_locked=True))
        await self.conn.execute(table.update().where(table.c.id.in_(expired))
                                .values(fragments=[], content_expires_at=None))
        snapshots = schema.workspace_snapshots
        await self.erase_workspace_snapshots(snapshots.c.expires_at <= now, limit=100)

    async def revoke_workspace_snapshots(self, **where):
        table = schema.workspace_snapshots
        await self.erase_workspace_snapshots(sa.and_(*(table.c[field] == value for field, value in where.items())))

    async def erase_workspace_snapshots(self, condition, *, limit=None):
        snapshots, bodies = schema.workspace_snapshots, schema.workspace_sealed_artifacts
        query = sa.select(snapshots.c.id).where(condition, snapshots.c.seal_key.is_not(None))
        if limit is not None:
            query = query.order_by(snapshots.c.expires_at).limit(limit).with_for_update(skip_locked=True)
        ids = (await self.conn.execute(snapshots.update().where(snapshots.c.id.in_(query))
                                      .values(seal_key=None, payload=None, pages={}).returning(snapshots.c.id))).scalars().all()
        if ids:
            await self.conn.execute(bodies.delete().where(bodies.c.snapshot_id.in_(ids)))

    def __init__(self, connection, tasks):
        self.conn, self.tasks = connection, tasks

    async def get(self, name, key, *, lock=False):
        table = _TABLES[name]
        query = sa.select(table).where(table.c[_KEY[name]] == key)
        if lock:
            query = query.with_for_update()
        row = (await self.conn.execute(query)).mappings().first()
        return dict(row) if row else None

    async def run_binding(self, task_id):
        runs, entries, conv = (_TABLES[name] for name in ("runs", "entries", "conversations"))
        query = sa.select(entries, conv).select_from(
            runs.join(entries, runs.c.entry_id == entries.c.id).join(conv, entries.c.conversation_id == conv.c.id)
        ).where(runs.c.task_id == task_id)
        row = (await self.conn.execute(query)).mappings().first()
        if row is None:
            return None, None
        return ({column.key: row[column] for column in entries.c},
                {column.key: row[column] for column in conv.c})

    async def message_by_key(self, cid, key, *, preferred="turn"):
        table = _TABLES["entries"]
        # The previous API can accept an ordinary turn matching a wait's key.
        # After re-upgrade, allow both original requests to retrieve their rows.
        query = sa.select(table).where(table.c.conversation_id == cid, table.c.key == key,
                                       table.c.kind.in_(("turn", WAIT_ENTRY))).order_by(
                                           (table.c.kind == preferred).desc(), table.c.position).limit(1)
        row = (await self.conn.execute(query)).mappings().first()
        return dict(row) if row else None

    async def pending_workspace_wait(self, cid):
        table = _TABLES["entries"]
        query = sa.select(table).where(table.c.conversation_id == cid, table.c.kind == WAIT_ENTRY,
                                       table.c.body["workspace_wait"]["status"].astext == WAITING_LOCAL).limit(1)
        row = (await self.conn.execute(query)).mappings().first()
        return dict(row) if row else None

    async def rows(self, name, where, *, gt=None, lt=None, order=None, descending=False, limit=None):
        table = _TABLES[name]
        query = sa.select(table).where(
            *(table.c[k] == v for k, v in where.items()),
            *(table.c[k] > v for k, v in (gt or {}).items()),
            *(table.c[k] < v for k, v in (lt or {}).items()))
        if order:
            query = query.order_by(table.c[order].desc() if descending else table.c[order])
        if limit is not None:
            query = query.limit(limit)
        return [dict(row) for row in (await self.conn.execute(query)).mappings()]

    async def feishu_ready_replies(self, limit):
        messages, tasks = schema.dialogue_feishu_inbound, schema.tasks
        query = (sa.select(messages).outerjoin(tasks, tasks.c.id == messages.c.task_id)
                 .where(messages.c.status == "queued", sa.or_(tasks.c.id.is_(None), tasks.c.status.in_(_TERMINAL)))
                 .order_by(messages.c.created_at, messages.c.arrival, messages.c.id).limit(limit))
        return [dict(row) for row in (await self.conn.execute(query)).mappings()]

    async def insert(self, name, values):
        table = _TABLES[name]
        return dict((await self.conn.execute(table.insert().values(values).returning(*table.c))).mappings().one())

    async def update(self, name, key, values):
        if not values:
            return await self.get(name, key)
        table = _TABLES[name]
        stmt = table.update().where(table.c[_KEY[name]] == key).values(values).returning(*table.c)
        return dict((await self.conn.execute(stmt)).mappings().one())

    async def recent(self, name, where, before, limit):
        table = _TABLES[name]
        stamp = table.c.activity_at if name == "conversations" else table.c.created_at
        query = sa.select(table).where(table.c.deleted_at.is_(None), *(table.c[k] == v for k, v in where.items()))
        if name == "conversations":
            query = query.where(table.c.kind != "dara")
        if before is not None:
            pinned, at, key = before
            recent = sa.tuple_(stamp, table.c.id) < sa.tuple_(at, key)
            query = query.where(recent if pinned is None else
                                sa.or_(sa.and_(table.c.pinned == pinned, recent),
                                       sa.and_(table.c.pinned.is_(False), sa.literal(pinned))))
        return [dict(row) for row in (await self.conn.execute(
            query.order_by(table.c.pinned.desc(), stamp.desc(), table.c.id.desc()).limit(limit))).mappings()]

    async def search(self, conv, text, before, limit):
        table = _TABLES["entries"]
        query = sa.select(table).where(table.c.conversation_id == conv["id"], table.c.kind == "turn",
            table.c.position > conv["cleared"], sa.func.strpos(sa.func.lower(table.c.body["text"].astext), text.lower()) > 0)
        if before is not None:
            query = query.where(table.c.position < before)
        return [dict(row) for row in (await self.conn.execute(query.order_by(table.c.position.desc()).limit(limit))).mappings()]

    async def analysis_inputs(self, conversation, limit):
        table = _TABLES["entries"]
        body = table.c.body
        query = sa.select(table).where(
            table.c.conversation_id == conversation["id"],
            table.c.position > conversation["cleared"],
            table.c.kind == "turn",
            sa.func.jsonb_array_length(body["selected"]) > 0,
            sa.or_(body.has_key("workflow"), sa.and_(
                body["mode"].astext == "analysis", body["workflow_parent"].astext.is_(None))),
        ).order_by(table.c.position.desc()).limit(limit)
        return [dict(row) for row in (await self.conn.execute(query)).mappings()]

    async def latest_analysis_report(self, conversation):
        entries, tasks, verdicts = _TABLES["entries"], schema.tasks, schema.verifications
        verified = sa.exists().where(verdicts.c.task_id == tasks.c.id, verdicts.c.result_ref == tasks.c.result_ref,
                                     verdicts.c.status == "passed")
        query = sa.select(entries).join(tasks, entries.c.task_id == tasks.c.id).where(
            entries.c.conversation_id == conversation["id"], entries.c.kind == "turn",
            entries.c.body["mode"].astext == "analysis", entries.c.position > conversation["cleared"],
            tasks.c.scope_id == conversation["scope_id"], tasks.c.actor_id == conversation["actor_id"],
            tasks.c.status == "succeeded", verified,
        ).order_by(entries.c.position.desc()).limit(1)
        row = (await self.conn.execute(query)).mappings().first()
        return dict(row) if row else None

    async def finished_transforms(self, limit, after):
        flows, tasks = _TABLES["workflows"], schema.tasks
        query = sa.select(flows).outerjoin(tasks, tasks.c.id == flows.c.transform_task_id).where(
            flows.c.phase == "transforming",
            sa.or_(tasks.c.id.is_(None), tasks.c.status.in_(("succeeded", "failed", "cancelled"))))
        if after is not None:
            query = query.where(flows.c.id > after)
        return [dict(row) for row in (await self.conn.execute(query.order_by(flows.c.id).limit(limit))).mappings()]

    async def ensure_dara(self, row):
        table = _TABLES["conversations"]
        where = {k: row[k] for k in ("scope_id", "actor_id", "kind")}
        # PostgreSQL needs the literal partial-index predicate even when reusing a generic plan.
        dara_kind = sa.literal("dara", literal_execute=True)
        statement = insert(table).values(row).on_conflict_do_nothing(
            index_elements=[table.c.scope_id, table.c.actor_id], index_where=table.c.kind == dara_kind)
        await self.conn.execute(statement)
        existing, = await self.rows("conversations", where)
        return existing

    async def task(self, scope, task_id, *, lock=False):
        from .postgres import _task
        query = sa.select(schema.tasks).where(schema.tasks.c.scope_id == scope, schema.tasks.c.id == task_id)
        row = (await self.conn.execute(query.with_for_update() if lock else query)).mappings().one()
        return _task(row)

    async def edit_goal(self, task, goal, now):
        await self.conn.execute(schema.tasks.update().where(schema.tasks.c.id == task.id)
            .values(goal=goal, updated_at=now, version=task.version + 1))

    async def profile(self, actor, changes, *, lock=False):
        table = schema.dialogue_profiles
        owner = {"scope_id": actor.scope_id, "actor_id": actor.actor_id}
        defaults = {"nickname": "", "use_memory": True, "memory_epoch": 0}
        if changes:
            updates = dict(changes)
            values = owner | defaults | changes
            if "use_memory" in changes:
                requested = changes["use_memory"]
                values["memory_epoch"] = int(not requested)
                updates["memory_epoch"] = table.c.memory_epoch + sa.case(
                    (table.c.use_memory.is_distinct_from(requested), 1), else_=0)
            statement = insert(table).values(values).on_conflict_do_update(
                index_elements=[table.c.scope_id, table.c.actor_id], set_=updates).returning(*table.c)
        else:
            statement = sa.select(table).where(table.c.scope_id == actor.scope_id, table.c.actor_id == actor.actor_id)
            if lock:
                statement = statement.with_for_update()
        row = (await self.conn.execute(statement)).mappings().first()
        if row is None and lock:
            # Lock the implicit defaults too, including a racing first profile edit.
            await self.conn.execute(insert(table).values(owner | defaults).on_conflict_do_nothing())
            row = (await self.conn.execute(statement)).mappings().one()
        return dict(row) if row else defaults

    async def paper_revisions_current(self, actor, revisions, now):
        table = schema.memories
        ids = [ref.rpartition("@")[0] for ref in revisions]
        rows = (await self.conn.execute(sa.select(table.c.id, table.c.version).where(
            table.c.id.in_(ids), table.c.scope_id == actor.scope_id, table.c.source_ref == f"user:{actor.actor_id}",
            table.c.kind == MemoryKind.PREFERENCE, table.c.status == MemoryStatus.CONFIRMED,
            table.c.subject_ref.is_(None), table.c.ended_at.is_(None),
            sa.or_(table.c.expires_at.is_(None), table.c.expires_at > now),
        ).order_by(table.c.id).with_for_update())).all()
        return {f"{row.id}@{row.version}" for row in rows} == set(revisions)

    async def create_task(self, task, *, replay=False):
        result = await self.tasks._create(self.conn, task)
        if not result.created and not replay:
            raise HarnessError("dialogue run key already exists")
        return result.task

    async def refresh_rows(self, conv):
        entries, task = _TABLES["entries"], schema.tasks
        query = sa.select(entries).outerjoin(task, entries.c.task_id == task.c.id).where(
            entries.c.conversation_id == conv["id"], entries.c.position > conv["cleared"],
            sa.or_(entries.c.kind == "notice", entries.c.projection != task.c.status,
                   sa.and_(entries.c.kind == WAIT_ENTRY, entries.c.body["workspace_wait"]["status"].astext == WAITING_LOCAL),
                   entries.c.body["sources"].cast(sa.Text) != "[]",
                   entries.c.body["notices"].cast(sa.Text) != "[]",
                   entries.c.body["personal_refs"].astext.is_not(None),
                   entries.c.body["memory_evidence"].astext.is_not(None),
                   entries.c.body["workspace_evidence_id"].astext.is_not(None),
                   entries.c.body["workspace_snapshot_id"].astext.is_not(None)))
        return [dict(row) for row in (await self.conn.execute(query)).mappings()]

    async def unseen(self, conv):
        table = _TABLES["entries"]
        query = sa.select(sa.func.count()).select_from(table).where(
            table.c.conversation_id == conv["id"], table.c.position > max(conv["seen"], conv["cleared"]),
            table.c.kind == "notice", table.c.projection != "unavailable")
        return (await self.conn.execute(query)).scalar_one()

    async def has_active_conversation_task(self, actor, cid):
        table = schema.tasks
        query = sa.select(table.c.id).where(
            table.c.scope_id == actor.scope_id, table.c.actor_id == actor.actor_id,
            table.c.conversation_id == cid, table.c.status.not_in(_TERMINAL),
        )
        return await self.conn.scalar(sa.select(query.exists()))

    async def has_resource_bound_turn(self, cid):
        table = _TABLES["entries"]
        body = table.c.body
        query = sa.select(table.c.id).where(
            table.c.conversation_id == cid,
            sa.or_(table.c.kind.not_in(("turn", WAIT_ENTRY)), body["workspace_wait"]["status"].astext == WAITING_LOCAL,
                   body["mode"].astext.is_distinct_from("text"),
                   *(sa.func.coalesce(body[field].astext, "[]") != "[]" for field in _RESOURCE_FIELDS)),
        )
        return await self.conn.scalar(sa.select(query.exists()))


    async def turns_ahead(self, cid, position):
        entries, tasks = _TABLES["entries"], schema.tasks
        query = sa.select(sa.func.count()).select_from(entries.join(tasks, tasks.c.id == entries.c.task_id)).where(
            entries.c.conversation_id == cid, entries.c.position < position,
            tasks.c.status.not_in(("succeeded", "failed", "cancelled")))
        flow = _TABLES["workflows"]
        reserved = sa.select(sa.func.count()).select_from(
            flow.join(entries, entries.c.task_id == flow.c.transform_task_id)
                .join(tasks, tasks.c.id == flow.c.transform_task_id)).where(
            flow.c.conversation_id == cid, flow.c.phase == "transforming", entries.c.position < position,
            tasks.c.status.not_in(("failed", "cancelled")))
        return (await self.conn.execute(sa.select(query.scalar_subquery() + reserved.scalar_subquery()))).scalar_one()


    async def lock_scope(self, scope):
        from .postgres_proactive import lock_scope

        await lock_scope(self.conn, scope)

    async def dataset_version(self, scope, path):
        from .postgres_proactive import PgSubscriptionRepository

        repo = PgSubscriptionRepository(self.tasks._db)
        return (await repo._current_versions(self.conn, scope, [path])).get(path)

    async def dataset_event(self, scope, event_id):
        from .postgres import _event

        table = schema.events
        row = (await self.conn.execute(sa.select(table).where(
            table.c.scope_id == scope, table.c.id == event_id,
        ))).mappings().first()
        return _event(row) if row else None

    async def append_event(self, event):
        return await self.tasks._db.append_event(self.conn, event)

    append_dataset_version = append_event

    async def linked_subscriptions(self, actor, conversations):
        runs, entries, table = _TABLES["runs"], _TABLES["entries"], schema.subscriptions
        ids = set(await self.conn.scalars(sa.select(runs.c.task_id).join(entries, runs.c.entry_id == entries.c.id)
                                         .where(entries.c.conversation_id.in_(conversations))))
        if not ids:
            return []
        records = await self.conn.scalars(sa.select(table.c.body).where(
            table.c.scope_id == actor.scope_id, table.c.body["owner_id"].astext == actor.actor_id,
            table.c.body["baseline_ref"].astext.is_not(None)).order_by(table.c.id))
        return [Subscription.model_validate(body) for body in records
                if await pg_baseline_task(self.conn, actor.scope_id, body["baseline_ref"]) in ids]

    async def deletion_tasks(self, actor, conversations, sources, subscriptions):
        from .postgres import _task

        tasks = schema.tasks
        query = sa.select(tasks).where(tasks.c.scope_id == actor.scope_id, tasks.c.actor_id == actor.actor_id,
            tasks.c.status.not_in(_TERMINAL), sa.or_(
                tasks.c.conversation_id.in_(conversations) & tasks.c.request_key.like("dialogue:%"),
                (tasks.c.capability_ref == "table_preview@1") & tasks.c.request_key.like("project-preview:%")
                    & (tasks.c.conversation_id.in_(conversations) | tasks.c.subject_ref.in_(sources)),
                tasks.c.subscription_id.in_(subscriptions))).order_by(tasks.c.id).with_for_update(nowait=True)
        try:
            return [_task(row) for row in (await self.conn.execute(query)).mappings()]
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == "55P03":
                raise DeletionBusy("conversation has an active task transition; retry deletion") from exc
            raise

    async def cancel(self, task, now):
        await self.tasks._cancel_locked(self.conn, task, "owner deleted conversation", now)

    async def revoke(self, sub, now):
        await self.tasks._revoke_locked(self.conn, sub, now)

    async def unfinished_deletions(self, limit):
        conv, projects, sources, flows = (_TABLES[name] for name in ("conversations", "projects", "sources", "workflows"))
        tasks = schema.tasks
        unfinished = tasks.c.status.in_(("queued", "running", "waiting"))
        turns = sa.select(1).where(tasks.c.conversation_id == conv.c.id, unfinished,
            sa.or_(tasks.c.request_key.like("dialogue:%"), tasks.c.capability_ref == "table_preview@1"))
        workflows = sa.select(1).where(flows.c.conversation_id == conv.c.id, flows.c.phase.in_(("transforming", "analyzing")))
        previews = sa.select(1).select_from(sources.join(tasks, tasks.c.subject_ref == sources.c.id)).where(
            sources.c.project_id == projects.c.id, tasks.c.capability_ref == "table_preview@1", unfinished)
        projects_to_fix = sa.select(sa.literal("projects"), projects.c.id, projects.c.scope_id, projects.c.actor_id).where(
            projects.c.deleted_at.is_not(None), previews.correlate(projects).exists())
        conversations_to_fix = sa.select(sa.literal("conversations"), conv.c.id, conv.c.scope_id, conv.c.actor_id).where(
            conv.c.deleted_at.is_not(None), sa.or_(turns.correlate(conv).exists(), workflows.correlate(conv).exists()))
        return (await self.conn.execute(projects_to_fix.union_all(conversations_to_fix).limit(limit))).all()


class PgDialogue:
    def __init__(self, db, tasks):
        self._db, self._tasks = db, tasks

    @asynccontextmanager
    async def transaction(self):
        async with self._db.engine.begin() as conn:
            yield _Pg(conn, self._tasks)


class _Memory(_Owned):
    async def clear_expired_workspace_evidence(self, now):
        rows = self.engine.rows["workspace_evidence"].values()
        expired = sorted((row for row in rows if row["content_expires_at"] is not None
                          and row["content_expires_at"] <= now), key=lambda row: row["content_expires_at"])
        for row in expired[:100]:
            await self.update("workspace_evidence", row["id"], {"fragments": [], "content_expires_at": None})
        expired = await self.rows("workspace_snapshots", {}, lt={"expires_at": now}, order="expires_at")
        await self.erase_workspace_snapshots(expired)

    async def revoke_workspace_snapshots(self, **where):
        await self.erase_workspace_snapshots(await self.rows("workspace_snapshots", where))

    async def erase_workspace_snapshots(self, rows):
        for row in rows:
            if row["seal_key"] is None:
                continue
            await self.update("workspace_snapshots", row["id"], {"seal_key": None, "payload": None, "pages": {}})
            for body in await self.rows("workspace_sealed_artifacts", {"snapshot_id": row["id"]}):
                key = body["id"]
                self.undo.append(("workspace_sealed_artifacts", key, self.engine.rows["workspace_sealed_artifacts"].pop(key)))

    async def dataset_version(self, scope, path):
        from .memory_proactive import current_versions

        return current_versions(self.engine.store, scope, {path}).get(path)

    async def dataset_event(self, scope, event_id):
        return deepcopy(next((event for event in self.engine.store.events
                              if event.scope_id == scope and event.id == event_id), None))

    async def append_event(self, event):
        return deepcopy(self.engine.store.append_event(event))

    append_dataset_version = append_event

    async def remove_research_exports(self, run_id):
        for row in await self.rows("research_run_exports", {"run_id": run_id}):
            row_id = row["id"]
            self.undo.append(("research_run_exports", row_id, self.engine.rows["research_run_exports"].pop(row_id)))

    async def remove_web_watch(self, rule_id):
        for row in await self.rows("web_changes", {"watch_id": rule_id}):
            self.undo.append(("web_changes", row["id"], self.engine.rows["web_changes"].pop(row["id"])))
        self.undo.append(("web_rules", rule_id, self.engine.rows["web_rules"].pop(rule_id)))

    def __init__(self, engine):
        self.engine = engine
        self.undo = []

    async def get(self, name, key, *, lock=False):
        return deepcopy(self.engine.rows[name].get(key))

    async def run_binding(self, task_id):
        run = await self.get("runs", task_id)
        entry = await self.get("entries", run["entry_id"]) if run else None
        conversation = await self.get("conversations", entry["conversation_id"]) if entry else None
        return entry, conversation

    async def message_by_key(self, cid, key, *, preferred="turn"):
        rows = await self.rows("entries", {"conversation_id": cid, "key": key})
        messages = [row for row in rows if row["kind"] in {"turn", WAIT_ENTRY}]
        return min(messages, key=lambda row: (row["kind"] != preferred, row["position"]), default=None)

    async def pending_workspace_wait(self, cid):
        rows = await self.rows("entries", {"conversation_id": cid, "kind": WAIT_ENTRY})
        return next((row for row in rows if row["body"]["workspace_wait"]["status"] == WAITING_LOCAL), None)

    async def rows(self, name, where, *, gt=None, lt=None, order=None, descending=False, limit=None):
        rows = [row for row in self.engine.rows[name].values()
                if all(row[k] == v for k, v in where.items())
                and all(row[k] > v for k, v in (gt or {}).items())
                and all(row[k] < v for k, v in (lt or {}).items())]
        if order:
            rows.sort(key=lambda row: row[order], reverse=descending)
        return deepcopy(rows[:limit])

    async def feishu_ready_replies(self, limit):
        tasks = self.engine.store.tasks
        ready = (row for row in self.engine.rows["feishu_inbound"].values() if row["status"] == "queued"
                 and ((task := tasks.get(row["task_id"])) is None or task.status.terminal))
        return deepcopy(sorted(ready, key=lambda row: (row["created_at"], row["arrival"], row["id"]))[:limit])

    async def insert(self, name, values):
        key = values[_KEY[name]]
        self.undo.append((name, key, None))
        self.engine.rows[name][key] = deepcopy(values)
        return deepcopy(values)

    async def update(self, name, key, values):
        before = self.engine.rows[name][key]
        self.undo.append((name, key, before))
        updated = before | deepcopy(values)
        self.engine.rows[name][key] = updated
        return deepcopy(updated)

    async def recent(self, name, where, before, limit):
        rows = await self.rows(name, where)
        stamp = "activity_at" if name == "conversations" else "created_at"
        if before:
            pinned, at, key = before
            rows = [row for row in rows if ((row[stamp], row["id"]) < (at, key) if pinned is None else
                    (row["pinned"], row[stamp], row["id"]) < (pinned, at, key))]
        return sorted((row for row in rows
                       if row["deleted_at"] is None and (name != "conversations" or row["kind"] != "dara")),
                      key=lambda row: (row["pinned"], row[stamp], row["id"]), reverse=True)[:limit]

    async def search(self, conv, text, before, limit):
        rows = await self.rows("entries", {"conversation_id": conv["id"], "kind": "turn"},
                               gt={"position": conv["cleared"]}, lt={"position": before} if before else None,
                               order="position", descending=True)
        return [row for row in rows if text.lower() in row["body"]["text"].lower()][:limit]

    async def analysis_inputs(self, conversation, limit):
        selected = [row for row in self.engine.rows["entries"].values()
                    if row["conversation_id"] == conversation["id"] and row["kind"] == "turn"
                    and row["position"] > conversation["cleared"] and row["body"].get("selected")
                    and (row["body"].get("workflow") or (
                        row["body"].get("mode") == "analysis" and not row["body"].get("workflow_parent")))]
        return deepcopy(sorted(selected, key=lambda row: row["position"], reverse=True)[:limit])

    async def latest_analysis_report(self, conversation):
        store = self.engine.store
        passed = {(row.task_id, row.result_ref) for row in store.verifications.values() if row.status == "passed"}
        entries = [row for row in self.engine.rows["entries"].values()
                   if row["conversation_id"] == conversation["id"] and row["kind"] == "turn"
                   and row["position"] > conversation["cleared"] and row["body"].get("mode") == "analysis"]
        for row in sorted(entries, key=lambda row: row["position"], reverse=True):
            task = store.tasks.get(row["task_id"])
            if (task and task.status == TaskStatus.SUCCEEDED and (task.id, task.result_ref) in passed
                    and (task.scope_id, task.actor_id) == (conversation["scope_id"], conversation["actor_id"])):
                return deepcopy(row)
        return None

    async def finished_transforms(self, limit, after):
        rows = await self.rows("workflows", {"phase": "transforming"}, gt={"id": after} if after else None, order="id")
        return [row for row in rows if (task := self.engine.store.tasks.get(row["transform_task_id"])) is None
                or task.status.terminal][:limit]

    async def ensure_dara(self, row):
        existing = await self.rows("conversations", {k: row[k] for k in ("scope_id", "actor_id", "kind")})
        return existing[0] if existing else await self.insert("conversations", row)

    async def task(self, scope, task_id, *, lock=False):
        task = self.engine.store.tasks[task_id]
        if task.scope_id != scope:
            raise NotFound("task not found")
        return deepcopy(task)

    async def edit_goal(self, task, goal, now):
        self.undo.append(("tasks", task.id, task))
        self.engine.store.tasks[task.id] = task.model_copy(update={
            "goal": goal, "updated_at": now, "version": task.version + 1})

    async def profile(self, actor, changes, *, lock=False):
        key = (actor.scope_id, actor.actor_id)
        previous = self.engine.rows["profiles"].get(key)
        current = {"nickname": "", "use_memory": True, "memory_epoch": 0} | (previous or {})
        value = current | changes
        if value["use_memory"] != current["use_memory"]:
            value["memory_epoch"] += 1
        if changes:
            self.undo.append(("profiles", key, previous))
            self.engine.rows["profiles"][key] = value
        return value

    async def paper_revisions_current(self, actor, revisions, now):
        for ref in revisions:
            identity, _, version = ref.rpartition("@")
            record = self.engine.store.memories.get(identity)
            if (record is None or record.scope_id != actor.scope_id or record.source_ref != f"user:{actor.actor_id}"
                    or record.kind != MemoryKind.PREFERENCE or record.status != MemoryStatus.CONFIRMED
                    or record.subject_ref is not None or not is_current(record, now) or str(record.version) != version):
                return False
        return True

    async def create_task(self, task, *, replay=False):
        result = self.engine.tasks._create(task)
        if result.created:
            self.engine.created_tasks.append(task)
        elif not replay:
            raise HarnessError("dialogue run key already exists")
        return result.task

    async def refresh_rows(self, conv):
        rows = await self.rows("entries", {"conversation_id": conv["id"]}, gt={"position": conv["cleared"]})
        return [row for row in rows if row["kind"] == "notice"
                or (row["kind"] == WAIT_ENTRY and row["body"]["workspace_wait"]["status"] == WAITING_LOCAL)
                or (row["task_id"] is not None and (
                    row["body"]["sources"] or row["body"]["notices"] or row["body"].get("personal_refs")
                    or row["body"].get("memory_evidence") or row["body"].get("workspace_evidence_id")
                    or row["body"].get("workspace_snapshot_id")
                    or row["projection"] != self.engine.store.tasks[row["task_id"]].status))]

    async def unseen(self, conv):
        rows = await self.rows("entries", {"conversation_id": conv["id"], "kind": "notice"},
                               gt={"position": max(conv["seen"], conv["cleared"])})
        return sum(row["projection"] != "unavailable" for row in rows)

    async def has_active_conversation_task(self, actor, cid):
        return any(
            task.scope_id == actor.scope_id and task.actor_id == actor.actor_id
            and task.conversation_id == cid and not task.status.terminal
            for task in self.engine.store.tasks.values()
        )

    async def has_resource_bound_turn(self, cid):
        return any(
            row["conversation_id"] == cid
            and (row["kind"] not in {"turn", WAIT_ENTRY} or row["body"].get("workspace_wait", {}).get("status") == WAITING_LOCAL
                 or row["body"].get("mode") != "text"
                 or any(row["body"].get(field) for field in _RESOURCE_FIELDS))
            for row in self.engine.rows["entries"].values()
        )


    async def turns_ahead(self, cid, position):
        rows = await self.rows("entries", {"conversation_id": cid, "kind": "turn"}, lt={"position": position})
        earlier_tasks = {row["task_id"]: self.engine.store.tasks[row["task_id"]].status for row in rows if row["task_id"]}
        reserved = await self.rows("workflows", {"conversation_id": cid, "phase": "transforming"})
        return (sum(not status.terminal for status in earlier_tasks.values())
                + sum(flow["id"] in earlier_tasks and earlier_tasks[flow["id"]] not in ("failed", "cancelled")
                      for flow in reserved))


    async def lock_scope(self, scope):
        # The memory transaction already owns the store lock.
        pass

    async def linked_subscriptions(self, actor, conversations):
        store = self.engine.store
        entries = {row["id"] for row in self.engine.rows["entries"].values() if row["conversation_id"] in conversations}
        ids = {run["task_id"] for run in self.engine.rows["runs"].values() if run["entry_id"] in entries}
        return [sub for sub in store.subscriptions.values() if sub.scope_id == actor.scope_id
                and sub.owner_id == actor.actor_id and sub.baseline_ref
                and memory_baseline_task(store, actor.scope_id, sub.baseline_ref) in ids]

    async def deletion_tasks(self, actor, conversations, sources, subscriptions):
        return sorted((task for task in self.engine.store.tasks.values()
            if task.scope_id == actor.scope_id and task.actor_id == actor.actor_id and not task.status.terminal
            and ((task.conversation_id in conversations and task.request_key.startswith("dialogue:"))
                 or (task.capability_ref == "table_preview@1" and task.request_key.startswith("project-preview:")
                     and (task.conversation_id in conversations or task.subject_ref in sources))
                 or task.subscription_id in subscriptions)), key=lambda task: task.id)

    async def cancel(self, task, now):
        self.undo.append(("tasks", task.id, task))
        if task.status in (TaskStatus.QUEUED, TaskStatus.WAITING):
            self.undo.extend(("actions", action.id, action) for action in self.engine.store.actions.values()
                             if action.task_id == task.id and action.status == ActionStatus.NEEDS_APPROVAL)
        self.engine.tasks._cancel_locked(task, "owner deleted conversation", now)

    async def revoke(self, sub, now):
        self.undo.append(("subscriptions", sub.id, sub))
        self.undo.extend(("inbox", item.id, item) for item in self.engine.store.inbox.values()
                         if item.subscription_id == sub.id and item.status == "pending")
        self.engine.tasks._revoke_locked(sub, now)

    async def unfinished_deletions(self, limit):
        rows = self.engine.rows
        conversations, projects = set(), set()
        for task in self.engine.store.tasks.values():
            if task.status.terminal or task.status == TaskStatus.CANCELLING:
                continue
            if task.request_key.startswith("dialogue:") or task.capability_ref == "table_preview@1":
                conversations.add(task.conversation_id)
            if task.capability_ref == "table_preview@1" and task.subject_ref in rows["sources"]:
                projects.add(rows["sources"][task.subject_ref]["project_id"])
        conversations.update(flow["conversation_id"] for flow in rows["workflows"].values()
                             if flow["phase"] in ("transforming", "analyzing"))
        return [(table, row["id"], row["scope_id"], row["actor_id"])
                for table, ids in (("projects", projects), ("conversations", conversations))
                for row in rows[table].values() if row["id"] in ids and row["deleted_at"] is not None][:limit]


class MemoryDialogue:
    def __init__(self, store, tasks):
        self.rows = {name: {} for name in (*_NAMES, "profiles")}
        self.store, self.tasks = store, tasks
        self.created_tasks = []

    def _session(self):
        self.rows.update(tasks=self.store.tasks, actions=self.store.actions,
                         subscriptions=self.store.subscriptions, inbox=self.store.inbox)
        return _Memory(self)

    @asynccontextmanager
    async def read(self):
        async with self.store.read():
            yield self._session()

    @asynccontextmanager
    async def transaction(self):
        async with self.store.lock:
            transaction = self._session()
            event_count = len(self.store.events)
            try:
                yield transaction
            except BaseException:
                for name, key, previous in reversed(transaction.undo):
                    if previous is None:
                        self.rows[name].pop(key, None)
                    else:
                        self.rows[name][key] = previous
                for task in self.created_tasks:
                    self.store.tasks.pop(task.id)
                    self.store.task_keys.pop((task.scope_id, task.request_key))
                for event in self.store.events[event_count:]:
                    if event.source_event_id is not None:
                        self.store.event_keys.pop((event.scope_id, event.source, event.source_event_id))
                del self.store.events[event_count:]
                raise
            finally:
                self.created_tasks.clear()

    def publishable(self, task, now):
        run = self.rows["runs"].get(task.id)
        if not run:
            return False
        entry = self.rows["entries"][run["entry_id"]]
        conv = self.rows["conversations"][entry["conversation_id"]]
        from ..personal.transform_types import FIXED_JOB_CAPABILITY

        if task.capability_ref == FIXED_JOB_CAPABILITY:
            from .memory_proactive import current_versions
            from ..fixed_jobs import grant_matches

            job = entry["body"].get("fixed_job")
            if not job:
                return False
            pin, = entry["body"]["selected"]
            current = current_versions(self.store, task.scope_id, {pin["logical"]}).get(pin["logical"])
            source = self.rows["sources"].get(job["source_id"])
            if (not source or source["project_id"] != conv["project_id"] or source["path"] != pin["logical"]
                    or not grant_matches(conv, job, self.rows["device_table_syncs"].get(job["sync_id"]),
                                         self.rows["local_devices"].get(job["device_id"]),
                                         self.rows["workspace_bindings"].get(job["binding_id"]), current, now)):
                return False
        if evidence_id := entry["body"].get("workspace_evidence_id"):
            evidence = self.rows["workspace_evidence"].get(evidence_id)
            if not evidence or not consumed_evidence_matches(
                evidence, conv, self.rows["local_devices"].get(evidence["device_id"]),
                self.rows["workspace_bindings"].get(evidence["binding_id"]), task.id, now,
            ):
                return False
        snapshot_id, snapshot_task = claimed_snapshot_reference(entry["body"], task.id)
        if snapshot_id:
            snapshot = self.rows["workspace_snapshots"].get(snapshot_id)
            if not snapshot or not snapshot_matches(
                snapshot, conv, self.rows["local_devices"].get(snapshot["device_id"]),
                self.rows["workspace_bindings"].get(snapshot["binding_id"]), snapshot_task, now,
            ):
                return False
        return (conv["deleted_at"] is None and entry["task_id"] == task.id and entry["position"] > conv["cleared"]
                and all(self.rows["sources"][pin["id"]]["active"] for pin in entry["body"]["sources"]
                        if not pin["id"].startswith("att_")))

    def ordered(self, task, conversation_id):
        run = self.rows["runs"].get(task.id)
        if run is None:
            return True
        if self.rows["conversations"][conversation_id]["deleted_at"] is not None:
            return False
        entry = self.rows["entries"][run["entry_id"]]
        for flow in self.rows["workflows"].values():
            if flow["phase"] == "transforming" and flow["conversation_id"] == conversation_id:
                parent = self.store.tasks[flow["transform_task_id"]]
                if parent.status not in ("failed", "cancelled") and parent.trigger_ref < task.trigger_ref:
                    return False
        return all(row["conversation_id"] != conversation_id or row["position"] >= entry["position"]
                   or row["kind"] != "turn" or row["task_id"] is None or self.store.tasks[row["task_id"]].status.terminal
                   for row in self.rows["entries"].values())


async def pg_publishable(conn, task, now, *, task_repository=None):
    runs, entries, conv, sources = (_TABLES[name] for name in ("runs", "entries", "conversations", "sources"))
    query = sa.select(entries.c.body, entries.c.position, conv.c.cleared, conv.c.deleted_at).select_from(
        runs.join(entries, runs.c.entry_id == entries.c.id).join(conv, entries.c.conversation_id == conv.c.id)
    ).where(runs.c.task_id == task.id, entries.c.task_id == task.id).with_for_update(read=True, of=conv)
    row = (await conn.execute(query)).one_or_none()
    if row is None or row.deleted_at is not None or row.position <= row.cleared:
        return False
    from ..personal.transform_types import FIXED_JOB_CAPABILITY

    if task.capability_ref == FIXED_JOB_CAPABILITY:
        from ..fixed_jobs import job_live

        tx = _Pg(conn, task_repository)
        conversation = await tx.get("conversations", task.conversation_id)
        job = row.body.get("fixed_job")
        if not job or not conversation:
            return False
        # The output binding has a project foreign key. Take that business
        # lock before the final lease/deadline check in the commit caller.
        project = await tx.get("projects", conversation["project_id"], lock=True)
        if (not project or project["deleted_at"] is not None
                or (project["scope_id"], project["actor_id"]) != (task.scope_id, task.actor_id)):
            return False
        pin, = row.body["selected"]
        if not await job_live(tx, conversation, job, pin["logical"], now):
            return False
    if evidence_id := row.body.get("workspace_evidence_id"):
        from ..contracts import Actor

        tx = _Pg(conn, None)
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        conversation = await tx.get("conversations", task.conversation_id)
        try:
            await consumed_evidence(tx, actor, conversation, evidence_id, task.id, now, lock=True)
        except NotFound:
            return False
    snapshot_id, snapshot_task = claimed_snapshot_reference(row.body, task.id)
    if snapshot_id:
        from ..contracts import Actor

        tx = _Pg(conn, None)
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        conversation = await tx.get("conversations", task.conversation_id)
        try:
            await consumed_snapshot(tx, actor, conversation, snapshot_id, snapshot_task, now, lock=True)
        except NotFound:
            return False
    ids = {pin["id"] for pin in row.body["sources"] if not pin["id"].startswith("att_")}
    if not ids:
        return True
    selected = (await conn.execute(sa.select(sources.c.id, sources.c.active)
        .where(sources.c.id.in_(ids)).order_by(sources.c.id).with_for_update(read=True))).all()
    return len(selected) == len(ids) and all(active for _, active in selected)


def pg_ordered():
    tasks = schema.tasks
    conv = _TABLES["conversations"]
    prior = tasks.alias("earlier_dialogue_turn")
    unfinished = sa.select(1).where(
        prior.c.conversation_id == tasks.c.conversation_id, prior.c.scope_id == tasks.c.scope_id,
        prior.c.trigger_ref.like("dialogue-position:%"), prior.c.trigger_ref < tasks.c.trigger_ref,
        prior.c.status.not_in(("succeeded", "failed", "cancelled")))
    flow = _TABLES["workflows"]
    deferred = sa.select(1).select_from(flow.join(prior, prior.c.id == flow.c.transform_task_id)).where(
        flow.c.phase == "transforming", flow.c.conversation_id == tasks.c.conversation_id,
        prior.c.status.not_in(("failed", "cancelled")), prior.c.trigger_ref < tasks.c.trigger_ref)
    live = sa.select(1).where(conv.c.id == tasks.c.conversation_id, conv.c.deleted_at.is_(None))
    return sa.or_(~tasks.c.request_key.like("dialogue:%"),
                  sa.and_(live.correlate(tasks).exists(), ~unfinished.correlate(tasks).exists(),
                          ~deferred.correlate(tasks).exists()))


async def pg_dialogue_live_at_claim(conn, task):
    if not task.request_key.startswith("dialogue:"):
        return True
    conv = _TABLES["conversations"]
    row = (await conn.execute(sa.select(conv.c.deleted_at).where(conv.c.id == task.conversation_id)
                              .with_for_update(read=True))).first()
    return row is not None and row.deleted_at is None
