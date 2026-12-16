"""Account-owned research runs with a shared, restart-safe execution slot."""
import asyncio
from datetime import timedelta
from hashlib import sha256
import json
import logging
from uuid import uuid4

from .contracts import Actor, ErrorCode, HarnessError, IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound
from .research_evaluation_formal import FormalEvaluationRunner
from .research_benchmarks import SAMPLES
from .research_evaluation_runner import CARD_IDS, EvaluationFailure, EvaluationRunner, EvaluationTimeout

log = logging.getLogger(__name__)
_TABLE = "research_evaluation_runs"
_FORMAL_TABLE = "research_formal_evaluation_runs"
_QUEUE_LOCK = "harness.research-evaluations.queue"
_QUEUE_LIMIT = 32
_LEASE = timedelta(seconds=180)
_FORMAL_LEASE = timedelta(seconds=540)
_FORMAL_MAX_QUEUE_AGE = timedelta(minutes=10)
_POLL_SECONDS = 0.5
_RECOVERY_PROBLEM = "执行服务中断，运行超时。请提交新运行。"
_FAILURE_PROBLEM = "离线验证执行失败。请稍后重试。"
_FORMAL_FAILURE = "正式评测执行中断，未取得有效评分。模型调用可能已计费。"
_FORMAL_EXPIRED = "正式评测的排队确认已过期。请重新确认后提交。"
_FORMAL_FORBIDDEN = "当前账号未获授权启动正式评测。"
_VIEW_FIELDS = ("id", "cases", "status", "created_at", "updated_at", "cancel_requested", "result", "problem")


def _owner(actor):
    return {"scope_id": actor.scope_id, "actor_id": actor.actor_id}


class _FormalForbidden(HarnessError):
    code = ErrorCode.FORBIDDEN


def _view(row, table=_TABLE, *, include_result=True):
    public = {field: row[field] for field in _VIEW_FIELDS}
    if table == _FORMAL_TABLE:
        public["suite"] = public.pop("cases")[0]
    if not include_result:
        public["result"] = None
    return public


async def _owned(tx, table, actor, run_id, *, lock=False):
    row = await tx.get(table, run_id, lock=lock)
    if row is None or (row["scope_id"], row["actor_id"]) != (actor.scope_id, actor.actor_id):
        raise NotFound("找不到该评测运行。")
    return row


class ResearchEvaluations:
    def __init__(self, store, clock, *, features=None, config=None):
        self.config = config
        self.features = features or {}
        self.store, self.clock = store, clock
        self.runner = EvaluationRunner()
        self.formal = FormalEvaluationRunner()
        self.local = None

    async def workbench(self, actor, *, desktop):
        from .research_scores import legacy_score, published_scores

        local = self.local
        desktop = bool(desktop and local and local.owns(actor))
        board = {"mode": "viewer", "results": []}
        if local and local.owns(actor):
            board = await local.board(desktop=desktop)
        if local is None:
            board["results"].extend(await asyncio.to_thread(published_scores, actor))
        async with self.store.transaction() as tx:
            for table in ((_FORMAL_TABLE, _TABLE) if desktop else (_FORMAL_TABLE,)):
                records = await tx.rows(table, _owner(actor), order="created_at", descending=True, limit=100)
                for record in records:
                    if score := legacy_score(record, offline=table == _TABLE):
                        board["results"].append(score)
        board["results"].sort(key=lambda row: row["updated_at"], reverse=True)
        return board

    def catalog(self):
        return self.runner.catalog()

    def formal_catalog(self, actor):
        return self.formal.catalog(actor)

    async def formal_availability(self, actor):
        catalog = self.formal_catalog(actor)
        if not catalog["enabled"] or not self.formal.authorized(actor):
            return catalog
        # Match the deployment-wide cumulative count used by _enqueue. This is
        # a read-only estimate. Admission still rechecks under the queue lock.
        limit = self.formal.limit()
        async with self.store.transaction() as tx:
            used = len(await tx.rows(_FORMAL_TABLE, {}, limit=limit))
        catalog = dict(catalog, run_limit=limit, runs_remaining=max(0, limit - used))
        if used >= limit:
            reason = "此部署的正式评测额度已用完。"
            catalog.update(enabled=False, reason=reason)
            for group in ("cards", "benchmarks"):
                if group in catalog:
                    catalog[group] = [
                        dict(card, available=False, reason=card.get("reason") or reason) for card in catalog[group]
                    ]
        return catalog

    async def create(self, actor, cases, key):
        # Treat the selection as a set, with stable order for idempotency and execution.
        selected = set(cases)
        if not 1 <= len(selected) <= 2 or not selected.issubset(CARD_IDS):
            raise InvalidRequest("请选择 1 到 2 张已登记的评测卡。")
        selection = [card for card in CARD_IDS if card in selected]
        return await self._enqueue(_TABLE, actor, selection, key, self.catalog(), _QUEUE_LIMIT)

    async def create_formal(self, actor, suite, confirmed, key):
        if confirmed is not True or suite not in {"appworld", "sheet", *SAMPLES}:
            raise InvalidRequest("请选择一个正式评测并确认模型调用可能计费。")
        if not self.formal.authorized(actor):
            raise _FormalForbidden(_FORMAL_FORBIDDEN)
        return await self._enqueue(_FORMAL_TABLE, actor, [suite], key, self.formal_catalog(actor), self.formal.limit())

    async def _enqueue(self, table, actor, selection, key, catalog, limit):
        formal = table == _FORMAL_TABLE
        fields = [actor.scope_id, actor.actor_id, key]
        if formal:
            fields = ["formal", "confirm_paid", True, *fields]
        identity = json.dumps(fields, ensure_ascii=True)
        run_id = "eval_" + sha256(identity.encode()).hexdigest()
        async with self.store.transaction() as tx:
            await tx.lock_scope(_QUEUE_LOCK)
            existing = await tx.get(table, run_id)
            if existing is not None:
                if existing["cases"] != selection:
                    raise IdempotencyConflict("此提交标识已用于另一组评测卡。")
                return _view(existing, table)
            if not catalog["enabled"]:
                raise InvalidTransition(catalog["reason"] or "评测执行暂不可用。")
            available = {card["id"]: card for card in catalog.get("benchmarks", catalog["cards"])}
            for case in selection:
                card = available.get(case)
                if card is None or not card["available"]:
                    raise InvalidTransition((card or {}).get("reason") or "所选评测卡暂不可用。")
            quota_scope = {} if formal else {"status": "queued"}
            if limit <= 0 or len(await tx.rows(table, quota_scope, limit=limit)) >= limit:
                raise InvalidTransition("此部署的正式评测额度已用完。" if formal else "评测队列已满，请稍后重试。")
            now = self.clock()
            row = await tx.insert(table, {
                "id": run_id, **_owner(actor), "cases": selection, "status": "queued",
                "created_at": now, "updated_at": now, "cancel_requested": False,
                "lease_token": None, "lease_until": None, "result": None, "problem": None,
            })
        return _view(row, table)

    async def list(self, actor, *, limit, formal=False):
        table = _FORMAL_TABLE if formal else _TABLE
        async with self.store.transaction() as tx:
            rows = await tx.rows(table, _owner(actor), order="created_at", descending=True, limit=limit)
        return {"items": [_view(row, table, include_result=False) for row in rows]}

    async def get(self, actor, run_id, *, formal=False):
        table = _FORMAL_TABLE if formal else _TABLE
        async with self.store.transaction() as tx:
            return _view(await _owned(tx, table, actor, run_id), table)

    async def cancel(self, actor, run_id, *, formal=False):
        table = _FORMAL_TABLE if formal else _TABLE
        async with self.store.transaction() as tx:
            row = await _owned(tx, table, actor, run_id, lock=True)
            if row["status"] == "queued":
                row = await tx.update(table, run_id, {
                    "status": "cancelled", "updated_at": self.clock(),
                })
            elif row["status"] == "running" and not row["cancel_requested"]:
                row = await tx.update(table, run_id, {
                    "cancel_requested": True, "updated_at": self.clock(),
                })
        return _view(row, table)

    async def _claim(self, enabled=(_TABLE,)):
        async with self.store.transaction() as tx:
            # One child across scheduler processes. Cancellation holds the slot until the child stops.
            await tx.lock_scope(_QUEUE_LOCK)
            now = self.clock()
            for table in (_TABLE, _FORMAL_TABLE):
                for item in await tx.rows(table, {"status": "running"}, limit=1):
                    row = await tx.get(table, item["id"], lock=True)
                    if row["status"] == "running":
                        if row["lease_until"] > now:
                            return None
                        problem = _FORMAL_FAILURE if table == _FORMAL_TABLE else _RECOVERY_PROBLEM
                        await self._finish(tx, table, row, "timed_out", problem=problem)
            for item in await tx.rows(_FORMAL_TABLE, {"status": "queued"},
                                      lt={"created_at": now - _FORMAL_MAX_QUEUE_AGE}, limit=20):
                row = await tx.get(_FORMAL_TABLE, item["id"], lock=True)
                if row["status"] == "queued":
                    await self._finish(tx, _FORMAL_TABLE, row, "failed", problem=_FORMAL_EXPIRED)
            candidates = []
            for table in enabled:
                for item in await tx.rows(table, {"status": "queued"}, order="created_at", limit=1):
                    candidates.append((table, item))
            for table, item in sorted(candidates, key=lambda candidate: candidate[1]["created_at"]):
                row = await tx.get(table, item["id"], lock=True)
                if row["status"] == "queued":
                    duration = _FORMAL_LEASE if table == _FORMAL_TABLE else _LEASE
                    updated = await tx.update(table, row["id"], {
                        "status": "running", "updated_at": now,
                        "lease_token": uuid4().hex, "lease_until": now + duration,
                    })
                    return table, updated
        return None

    async def _finish(self, tx, table, row, status, *, problem=None, result=None):
        if row["cancel_requested"]:
            status, problem, result = "cancelled", None, None
        await tx.update(table, row["id"], {
            "status": status, "updated_at": self.clock(), "cancel_requested": False,
            "lease_token": None, "lease_until": None, "result": result, "problem": problem,
        })

    async def _run_claim(self, table, claim):
        from .evaluation_profile import product_profile

        profile = product_profile(self.config, self.features.get(claim["scope_id"]))
        if table == _TABLE:
            return "completed", None, await self.runner.run(
                claim["cases"], features=profile)
        if self.clock() >= claim["created_at"] + _FORMAL_MAX_QUEUE_AGE:
            return "failed", _FORMAL_EXPIRED, None
        async with self.store.transaction() as tx:
            row = await tx.get(table, claim["id"])
        if row["cancel_requested"] or row["lease_token"] != claim["lease_token"]:
            return "cancelled", None, None
        actor = Actor(scope_id=claim["scope_id"], actor_id=claim["actor_id"])
        if not self.formal.authorized(actor):
            return "failed", _FORMAL_FORBIDDEN, None
        return await self.formal.run(claim["cases"][0], actor, features=profile)

    async def _execute(self, table, claim):
        child = asyncio.create_task(self._run_claim(table, claim))
        try:
            while not child.done():
                done, _ = await asyncio.wait((child,), timeout=_POLL_SECONDS)
                if done:
                    break
                async with self.store.transaction() as tx:
                    row = await tx.get(table, claim["id"])
                if row["lease_token"] != claim["lease_token"] or row["cancel_requested"]:
                    return "cancelled", None, None
            return child.result()
        except EvaluationTimeout as exc:
            return "timed_out", str(exc), None
        except EvaluationFailure as exc:
            return "failed", str(exc), None
        finally:
            child.cancel()
            await asyncio.gather(child, return_exceptions=True)

    async def tick(self):
        enabled = []
        if self.catalog()["enabled"]:
            enabled.append(_TABLE)
        if self.formal.configured():
            enabled.append(_FORMAL_TABLE)
        if not enabled:
            return
        claimed = await self._claim(enabled)
        if claimed is None:
            return
        table, claim = claimed
        try:
            status, problem, result = await self._execute(table, claim)
        except Exception as exc:
            log.warning("Research evaluation %s failed (%s)", claim["id"], type(exc).__name__)
            status, problem, result = "failed", _FORMAL_FAILURE if table == _FORMAL_TABLE else _FAILURE_PROBLEM, None
        async with self.store.transaction() as tx:
            row = await tx.get(table, claim["id"], lock=True)
            if row["lease_token"] == claim["lease_token"]:
                await self._finish(tx, table, row, status, problem=problem, result=result)
