"""Small SQL and memory transaction primitives for the dialogue repository."""
from contextlib import asynccontextmanager
from copy import deepcopy

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from ..contracts import HarnessError, NotFound
from . import schema

_NAMES = ("projects", "sources", "conversations", "entries", "runs")
_TABLES = dict(zip(_NAMES, schema.dialogue_tables))
_KEY = {name: "task_id" if name == "runs" else "id" for name in _NAMES}


class _Owned:
    async def owned(self, table, key, actor, *, lock=False):
        row = await self.get(table, key, lock=lock)
        if not row or (row["scope_id"], row["actor_id"]) != (actor.scope_id, actor.actor_id):
            raise NotFound("conversation or project not found")
        return row


class _Pg(_Owned):
    def __init__(self, connection, tasks):
        self.conn, self.tasks = connection, tasks

    async def get(self, name, key, *, lock=False):
        table = _TABLES[name]
        query = sa.select(table).where(table.c[_KEY[name]] == key)
        if lock:
            query = query.with_for_update()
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
        query = sa.select(table).where(*(table.c[k] == v for k, v in where.items()))
        if name == "conversations":
            query = query.where(table.c.kind != "dara")
        if before is not None:
            query = query.where(sa.tuple_(stamp, table.c.id) < sa.tuple_(*before))
        return [dict(row) for row in (await self.conn.execute(
            query.order_by(stamp.desc(), table.c.id.desc()).limit(limit))).mappings()]

    async def search(self, conv, text, before, limit):
        table = _TABLES["entries"]
        query = sa.select(table).where(table.c.conversation_id == conv["id"], table.c.kind == "turn",
            table.c.position > conv["cleared"], sa.func.strpos(sa.func.lower(table.c.body["text"].astext), text.lower()) > 0)
        if before is not None:
            query = query.where(table.c.position < before)
        return [dict(row) for row in (await self.conn.execute(query.order_by(table.c.position.desc()).limit(limit))).mappings()]

    async def ensure_dara(self, row):
        table = _TABLES["conversations"]
        where = {k: row[k] for k in ("scope_id", "actor_id", "kind")}
        statement = insert(table).values(row).on_conflict_do_nothing(
            index_elements=[table.c.scope_id, table.c.actor_id], index_where=table.c.kind == "dara")
        await self.conn.execute(statement)
        existing, = await self.rows("conversations", where)
        return existing

    async def task(self, scope, task_id):
        from .postgres import _task
        row = (await self.conn.execute(sa.select(schema.tasks).where(
            schema.tasks.c.scope_id == scope, schema.tasks.c.id == task_id))).mappings().one()
        return _task(row)

    async def create_task(self, task):
        result = await self.tasks._create(self.conn, task)
        if not result.created:
            raise HarnessError("dialogue run key already exists")

    async def refresh_rows(self, conv):
        entries, task = _TABLES["entries"], schema.tasks
        query = sa.select(entries).outerjoin(task, entries.c.task_id == task.c.id).where(
            entries.c.conversation_id == conv["id"], entries.c.position > conv["cleared"],
            sa.or_(entries.c.kind == "notice", entries.c.projection != task.c.status,
                   entries.c.body["sources"].cast(sa.Text) != "[]",
                   entries.c.body["notices"].cast(sa.Text) != "[]"))
        return [dict(row) for row in (await self.conn.execute(query)).mappings()]

    async def unseen(self, conv):
        table = _TABLES["entries"]
        query = sa.select(sa.func.count()).select_from(table).where(
            table.c.conversation_id == conv["id"], table.c.position > max(conv["seen"], conv["cleared"]),
            table.c.kind == "notice", table.c.projection != "unavailable")
        return (await self.conn.execute(query)).scalar_one()


class PgDialogue:
    def __init__(self, db, tasks):
        self._db, self._tasks = db, tasks

    @asynccontextmanager
    async def transaction(self):
        async with self._db.engine.begin() as conn:
            yield _Pg(conn, self._tasks)


class _Memory(_Owned):
    def __init__(self, engine):
        self.engine = engine
        self.undo = []

    async def get(self, name, key, *, lock=False):
        return deepcopy(self.engine.rows[name].get(key))

    async def rows(self, name, where, *, gt=None, lt=None, order=None, descending=False, limit=None):
        rows = [row for row in self.engine.rows[name].values()
                if all(row[k] == v for k, v in where.items())
                and all(row[k] > v for k, v in (gt or {}).items())
                and all(row[k] < v for k, v in (lt or {}).items())]
        if order:
            rows.sort(key=lambda row: row[order], reverse=descending)
        return deepcopy(rows[:limit])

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
        return sorted((row for row in rows
                       if (name != "conversations" or row["kind"] != "dara")
                       and (before is None or (row[stamp], row["id"]) < before)),
                      key=lambda row: (row[stamp], row["id"]), reverse=True)[:limit]

    async def search(self, conv, text, before, limit):
        rows = await self.rows("entries", {"conversation_id": conv["id"], "kind": "turn"},
                               gt={"position": conv["cleared"]}, lt={"position": before} if before else None,
                               order="position", descending=True)
        return [row for row in rows if text.lower() in row["body"]["text"].lower()][:limit]

    async def ensure_dara(self, row):
        existing = await self.rows("conversations", {k: row[k] for k in ("scope_id", "actor_id", "kind")})
        return existing[0] if existing else await self.insert("conversations", row)

    async def task(self, scope, task_id):
        task = self.engine.store.tasks[task_id]
        if task.scope_id != scope:
            raise NotFound("task not found")
        return deepcopy(task)

    async def create_task(self, task):
        if self.engine.tasks._create(task).created:
            self.engine.created_tasks.append(task)
        else:
            raise HarnessError("dialogue run key already exists")

    async def refresh_rows(self, conv):
        rows = await self.rows("entries", {"conversation_id": conv["id"]}, gt={"position": conv["cleared"]})
        return [row for row in rows if row["kind"] == "notice" or row["body"]["sources"] or row["body"]["notices"]
                or row["projection"] != self.engine.store.tasks[row["task_id"]].status]

    async def unseen(self, conv):
        rows = await self.rows("entries", {"conversation_id": conv["id"], "kind": "notice"},
                               gt={"position": max(conv["seen"], conv["cleared"])})
        return sum(row["projection"] != "unavailable" for row in rows)


class MemoryDialogue:
    def __init__(self, store, tasks):
        self.rows = {name: {} for name in _NAMES}
        self.store, self.tasks = store, tasks
        self.created_tasks = []

    @asynccontextmanager
    async def transaction(self):
        async with self.store.lock:
            transaction = _Memory(self)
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
                del self.store.events[event_count:]
                raise
            finally:
                self.created_tasks.clear()

    def publishable(self, task):
        run = self.rows["runs"].get(task.id)
        if not run:
            return False
        entry = self.rows["entries"][run["entry_id"]]
        conv = self.rows["conversations"][entry["conversation_id"]]
        return (entry["task_id"] == task.id and entry["position"] > conv["cleared"]
                and all(self.rows["sources"][pin["id"]]["active"] for pin in entry["body"]["sources"]))

    def ordered(self, task, conversation_id):
        run = self.rows["runs"].get(task.id)
        if run is None:
            return True
        entry = self.rows["entries"][run["entry_id"]]
        return all(row["conversation_id"] != conversation_id or row["position"] >= entry["position"]
                   or row["kind"] != "turn" or self.store.tasks[row["task_id"]].status.terminal
                   for row in self.rows["entries"].values())


async def pg_publishable(conn, task):
    runs, entries, conv, sources = (_TABLES[name] for name in ("runs", "entries", "conversations", "sources"))
    query = sa.select(entries.c.body, entries.c.position, conv.c.cleared).select_from(
        runs.join(entries, runs.c.entry_id == entries.c.id).join(conv, entries.c.conversation_id == conv.c.id)
    ).where(runs.c.task_id == task.id, entries.c.task_id == task.id).with_for_update(read=True, of=conv)
    row = (await conn.execute(query)).one_or_none()
    if row is None or row.position <= row.cleared:
        return False
    ids = {pin["id"] for pin in row.body["sources"]}
    if not ids:
        return True
    selected = (await conn.execute(sa.select(sources.c.id, sources.c.active)
        .where(sources.c.id.in_(ids)).order_by(sources.c.id).with_for_update(read=True))).all()
    return len(selected) == len(ids) and all(active for _, active in selected)


def pg_ordered():
    tasks = schema.tasks
    prior = tasks.alias("earlier_dialogue_turn")
    unfinished = sa.select(1).where(
        prior.c.conversation_id == tasks.c.conversation_id, prior.c.scope_id == tasks.c.scope_id,
        prior.c.trigger_ref.like("dialogue-position:%"), prior.c.trigger_ref < tasks.c.trigger_ref,
        prior.c.status.not_in(("succeeded", "failed", "cancelled")))
    return sa.or_(~tasks.c.request_key.like("dialogue:%"), ~unfinished.correlate(tasks).exists())
