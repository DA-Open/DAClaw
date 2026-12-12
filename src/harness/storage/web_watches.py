"""Durable website check leases and a transactional change/delivery journal."""
from datetime import timedelta
from uuid import uuid4

from ..contracts import InvalidRequest, new_id, utcnow

INTERVALS = (15, 60, 360, 1440)
LEASE = timedelta(minutes=3)
SAMPLE_LIMIT = 32000
_RULE_PUBLIC = ("id", "name", "url", "interval_minutes", "paused", "created_at", "next_check_at",
                "last_checked_at", "last_changed_at", "last_status", "last_error")
_CHANGE_PUBLIC = ("id", "watch_id", "scope_id", "actor_id", "name", "url", "created_at", "title",
                  "summary", "delivery_status", "delivery_updated_at")


def _owner(actor):
    return {"scope_id": actor.scope_id, "actor_id": actor.actor_id}


def _public(row, fields):
    return {key: row[key] for key in fields}


def _name(value):
    text = value.strip()
    if not 0 < len(text) <= 120 or not text.isprintable():
        raise InvalidRequest("请填写不超过 120 个字符的关注名称。")
    return text


def _interval(value):
    if value not in INTERVALS:
        raise InvalidRequest("请选择支持的检查间隔。")
    return value


def _summary(previous, current):
    end = min(len(previous), len(current))
    i = 0
    while i < end and previous[i] == current[i]:
        i += 1
    before = " ".join(previous[max(0, i - 32):i + 130].split())
    after = " ".join(current[max(0, i - 32):i + 130].split())
    if before == after:
        return "网页正文已更新，请打开原网页查看。"
    return f"原文：{before or '（无）'}\n更新：{after or '（已移除）'}"


class WebWatches:
    def __init__(self, dialogue_store):
        self.store = dialogue_store

    async def _view(self, tx, row):
        latest = await tx.rows("web_changes", {"watch_id": row["id"]}, order="created_at", descending=True, limit=1)
        return _public(row, _RULE_PUBLIC) | {"latest_change": _public(latest[0], _CHANGE_PUBLIC) if latest else None}

    async def list(self, actor):
        async with self.store.transaction() as tx:
            rows = await tx.rows("web_rules", _owner(actor), order="created_at", descending=True)
            return [await self._view(tx, row) for row in rows]

    async def create(self, actor, name, url, interval, now):
        from ..personal.web_page import normalize_public_url

        try:
            url = normalize_public_url(url)
        except ValueError as exc:
            raise InvalidRequest(str(exc)) from None
        values = {"id": new_id("webwatch"), **_owner(actor), "name": _name(name), "url": url,
                  "interval_minutes": _interval(interval), "paused": False, "created_at": now,
                  "next_check_at": now, "last_checked_at": None, "last_changed_at": None, "last_status": "pending",
                  "last_error": None, "digest": None, "sample": None, "claim_token": None}
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            if len(await tx.rows("web_rules", _owner(actor), limit=32)) >= 32:
                raise InvalidRequest("每个账号最多保留 32 个网页关注。")
            return await self._view(tx, await tx.insert("web_rules", values))

    async def edit(self, actor, rule_id, changes, now):
        updates = {}
        if "interval_minutes" in changes:
            updates["interval_minutes"] = _interval(changes["interval_minutes"])
        if "name" in changes:
            updates["name"] = _name(changes["name"])
        async with self.store.transaction() as tx:
            rule = await tx.owned("web_rules", rule_id, actor, lock=True)
            paused = changes.get("paused", rule["paused"])
            if paused != rule["paused"]:
                updates.update(paused=paused, claim_token=None, next_check_at=None if paused else now)
                if paused:
                    for change in await tx.rows("web_changes", {"watch_id": rule_id, "ready": True}):
                        # If network I/O started, its outcome can already be ambiguous.
                        status = "unknown" if change["first_attempt_at"] else "skipped"
                        await tx.update("web_changes", change["id"], {"ready": False, "claim_token": None,
                                                                      "delivery_status": status, "delivery_updated_at": now})
                else:
                    # Resume with a fresh baseline; changes observed during pause stay silent.
                    updates.update(digest=None, sample=None, last_error=None, last_status="pending")
            elif not paused and "interval_minutes" in updates and rule["last_checked_at"]:
                due = rule["last_checked_at"] + timedelta(minutes=updates["interval_minutes"])
                updates.update(claim_token=None, next_check_at=max(now, due))
            return await self._view(tx, await tx.update("web_rules", rule_id, updates))

    async def delete(self, actor, rule_id):
        async with self.store.transaction() as tx:
            await tx.owned("web_rules", rule_id, actor, lock=True)
            await tx.remove_web_watch(rule_id)

    async def claim_due(self, now, limit=4):
        claims = []
        async with self.store.transaction() as tx:
            rows = await tx.rows("web_rules", {"paused": False}, lt={"next_check_at": now + timedelta(microseconds=1)},
                                 order="next_check_at", limit=limit)
            for row in sorted(rows, key=lambda r: r["id"]):
                rule = await tx.get("web_rules", row["id"], lock=True)
                if not rule or rule["paused"] or rule["next_check_at"] > now:
                    continue
                claims.append(await tx.update("web_rules", rule["id"], {"claim_token": str(uuid4()),
                                                                         "next_check_at": now + LEASE}))
        return claims

    async def defer(self, rule, now):
        async with self.store.transaction() as tx:
            row = await tx.get("web_rules", rule["id"], lock=True)
            if not row or row["paused"] or not rule.get("claim_token") or row["claim_token"] != rule["claim_token"]:
                return False
            await tx.update("web_rules", row["id"], {"claim_token": None,
                                                     "next_check_at": now + timedelta(minutes=row["interval_minutes"])})
            return True

    async def complete(self, rule, now, *, snapshot=None, error=None):
        if (snapshot is None) == (error is None):
            raise ValueError("supply either a snapshot or an error")
        async with self.store.transaction() as tx:
            row = await tx.get("web_rules", rule["id"], lock=True)
            if not row or row["paused"] or not rule.get("claim_token") or row["claim_token"] != rule["claim_token"]:
                return False
            updates = {"claim_token": None, "last_checked_at": now, "last_error": None,
                       "next_check_at": now + timedelta(minutes=row["interval_minutes"])}
            if error is not None:
                updates.update(last_status="error", last_error=str(error)[:300])
            else:
                sample = snapshot.text[:SAMPLE_LIMIT]
                different = row["digest"] is not None and row["digest"] != snapshot.digest
                updates.update(last_status="changed" if different else ("baseline" if row["digest"] is None else "unchanged"),
                               digest=snapshot.digest, sample=sample)
                if different:
                    updates["last_changed_at"] = now
                    change = {"id": new_id("webchange"), "watch_id": row["id"], "scope_id": row["scope_id"],
                              "actor_id": row["actor_id"], "name": row["name"], "url": row["url"],
                              "created_at": now, "title": snapshot.title[:180] or row["name"],
                              "summary": _summary(row["sample"] or "", sample), "delivery_status": "pending",
                              "delivery_updated_at": now,
                              "ready": True, "available_at": now, "claim_token": None, "receipt": None,
                              "route_key": None, "first_attempt_at": None}
                    await tx.insert("web_changes", change)
            await tx.update("web_rules", row["id"], updates)
            return True

    async def history(self, actor, limit=None, *, watch_id=None):
        async with self.store.transaction() as tx:
            where = _owner(actor)
            if watch_id is not None:
                await tx.owned("web_rules", watch_id, actor)
                where["watch_id"] = watch_id
            rows = await tx.rows("web_changes", where, order="created_at", descending=True, limit=limit)
            return [_public(row, _CHANGE_PUBLIC) for row in rows]

    async def get_change(self, actor, change_id):
        async with self.store.transaction() as tx:
            return _public(await tx.owned("web_changes", change_id, actor), _CHANGE_PUBLIC)

    async def claim_changes(self, now, limit=8):
        claims = []
        async with self.store.transaction() as tx:
            rows = await tx.rows("web_changes", {"ready": True}, lt={"available_at": now + timedelta(microseconds=1)},
                                 order="available_at", limit=limit)
            for row in sorted(rows, key=lambda r: (r["watch_id"], r["id"])):
                rule = await tx.get("web_rules", row["watch_id"], lock=True)
                if not rule or rule["paused"]:
                    continue
                item = await tx.get("web_changes", row["id"], lock=True)
                if not item or not item["ready"] or item["available_at"] > now:
                    continue
                claims.append(await tx.update("web_changes", item["id"], {
                    "claim_token": str(uuid4()), "available_at": now + LEASE}))
        return claims

    async def _claimed(self, tx, change):
        rule = await tx.get("web_rules", change["watch_id"], lock=True)
        if not rule or rule["paused"]:
            return None
        row = await tx.get("web_changes", change["id"], lock=True)
        if row and row["ready"] and change.get("claim_token") and row["claim_token"] == change["claim_token"]:
            return row
        return None

    async def bind_route(self, change, route_key, now):
        async with self.store.transaction() as tx:
            row = await self._claimed(tx, change)
            if not row or row["available_at"] <= now or (row["route_key"] and row["route_key"] != route_key):
                return False
            if not row["route_key"]:
                await tx.update("web_changes", row["id"], {"route_key": route_key, "first_attempt_at": now})
            return True

    async def change_active(self, change, route_key=None, now=None):
        async with self.store.transaction() as tx:
            row = await self._claimed(tx, change)
            return bool(row and row["available_at"] > (now or utcnow()) and
                        (not route_key or row["route_key"] == route_key))

    async def finish_change(self, change, now, status, *, receipt=None):
        if status not in {"sent", "failed", "unknown", "skipped", "manual_confirmation_required", "retry"}:
            raise ValueError("invalid notification outcome")
        async with self.store.transaction() as tx:
            row = await self._claimed(tx, change)
            if not row:
                return False
            retry = status == "retry"
            await tx.update("web_changes", row["id"], {"ready": retry, "claim_token": None, "receipt": receipt,
                                                       "delivery_status": "unknown" if retry else status,
                                                       "delivery_updated_at": now,
                                                       "available_at": now + timedelta(minutes=1)})
            return True
