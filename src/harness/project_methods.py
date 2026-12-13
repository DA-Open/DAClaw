"""Save methods independently from the results of any month."""

from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from .contracts import IdempotencyConflict, InvalidRequest, NotFound, canonical_json

TABLE = "project_methods"
RECIPE = "order_refunds.v1"
LIMIT = 32


def method_view(row):
    return {key: row[key] for key in ("id", "project_id", "name", "spec", "created_at")}


class ProjectMethods:
    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    async def list(self, actor, project_id):
        async with self.store.transaction() as tx:
            await tx.owned("projects", project_id, actor)
            rows = await tx.rows(TABLE, {"project_id": project_id, "scope_id": actor.scope_id,
                                         "actor_id": actor.actor_id, "deleted_at": None},
                                 order="created_at", descending=True, limit=LIMIT)
            return [method_view(row) for row in rows]

    async def save(self, actor, project_id, key, *, name, output, conversation_id, flow_id, proof):
        if proof.get("recipe", proof.get("method")) != RECIPE or not proof.get("verified_result_ref"):
            raise NotFound("缺少已核验的项目方法。")
        # Record the repeatable mechanism. New runs choose new input versions
        # and read a newly authorized policy snapshot.
        spec = {"recipe": RECIPE, "columns": proof["columns"], "output": output,
                "condition": "两个月各有一份订单表和一份退款表，按确认的入账口径计算。",
                "formula": "本月净额 = 本月订单额 - 本月实退额",
                "verified_result_ref": proof["verified_result_ref"], "verified_flow_id": flow_id}
        identity = canonical_json([actor.scope_id, actor.actor_id, project_id, key])
        method_id = "pmethod_" + uuid5(NAMESPACE_URL, "daraos:project-method:" + identity).hex
        fingerprint = sha256(canonical_json([name, output, conversation_id, flow_id, spec]).encode()).hexdigest()
        now = self.clock()
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            await tx.owned("projects", project_id, actor, lock=True)
            conversation = await tx.owned("conversations", conversation_id, actor, lock=True)
            if conversation["project_id"] != project_id:
                raise NotFound("原核算不属于本项目。")
            prior = await tx.get(TABLE, method_id)
            if prior is not None:
                if prior["deleted_at"] is not None or prior["request_fingerprint"] != fingerprint:
                    raise IdempotencyConflict("原操作对应其他方法，或原方法已撤回。")
                return method_view(prior)
            owner = {"scope_id": actor.scope_id, "actor_id": actor.actor_id, "project_id": project_id}
            if len(await tx.rows(TABLE, owner | {"deleted_at": None}, limit=LIMIT)) >= LIMIT:
                raise InvalidRequest("本项目已达方法数量上限，请先撤回一项。")
            record = await tx.insert(TABLE, owner | {"id": method_id, "name": name, "spec": spec,
                                                      "request_fingerprint": fingerprint, "created_at": now,
                                                      "deleted_at": None})
            return method_view(record)

    async def revoke(self, actor, project_id, method_id):
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            await tx.owned("projects", project_id, actor, lock=True)
            row = await tx.owned(TABLE, method_id, actor, lock=True, include_deleted=True)
            if row["project_id"] != project_id:
                raise NotFound("项目方法不可用。")
            if row["deleted_at"] is None:
                await tx.update(TABLE, method_id, {"deleted_at": self.clock()})
        return {"id": method_id, "revoked": True}
