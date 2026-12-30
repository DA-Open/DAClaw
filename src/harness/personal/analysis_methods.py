"""Project-only method hints. No archive text, identifiers or values enter the model."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from datetime import timedelta

import duckdb

from ..contracts import (
    ActionStatus, Actor, AgentRole, HarnessError, MemoryKind, MemoryStatus, RunLane, TaskStatus,
    TriggerType, canonical_hash,
)
from ..delivery.service import verified_result
from ..evaluation_profile import PROFILE_ENV
from ..results.checkers.analysis_time import allowed_time_intents
from ..capabilities.analysis import is_dialogue_analysis
from .recommendations import no_memory

MAX_AGE = timedelta(days=30)
MAX_HINT = 180
METHOD_KEY = "analysis_method_binding"


@dataclass(frozen=True)
class Aggregate:
    operation: str
    column: int | None
    cast: str | None
    group: int | None

    def hint(self, limit, corrected):
        value = f"#{self.column}" if self.column else "*"
        if self.cast:
            value = f"CAST({value} AS {self.cast})"
        pattern = f"{self.operation}({value})"
        if self.group:
            pattern += f" GROUP BY #{self.group}"
        preview = f" limit={limit}（仅预览）" if limit in (1, 5, 10, 20) else ""
        fix = "；直接聚合曾发生类型绑定错误" if corrected else ""
        if self.cast:
            fix += "；先核对小数、范围和异常值，避免转换损失"
        return (f"同项目已核验方法（仅参考，# 为当前列序号，从 1 开始）：data.query{preview}，"
                f"{pattern}{fix}。按本次问题核对字段、类型及粒度，重新查询当前数据。\n")


def aggregate(sql, meta):
    """Parse a tiny SELECT grammar, never execute archive SQL or open a database."""
    if not isinstance(sql, str) or not 0 < len(sql) <= 2048:
        return None
    # DuckDB token boundaries keep quotes opaque. Consume the entire statement;
    # even valid filters, joins, CTEs and nested expressions are out of scope.
    raw = sql.encode()
    offsets = [index for index, _ in duckdb.tokenize(sql)] + [len(raw)]
    tokens = [raw[a:b].decode().strip() for a, b in zip(offsets, offsets[1:])]
    fields = [col["name"] for col in meta["columns"]]

    def take(word):
        if tokens and tokens[0].upper() == word:
            tokens.pop(0)
            return True
        return False

    def require(word):
        if not take(word):
            raise ValueError

    def identifier():
        name = tokens.pop(0)
        if name.startswith('"') and name.endswith('"'):
            return name[1:-1].replace('""', '"')
        if not name.isidentifier():
            raise ValueError
        return name

    def column():
        return fields.index(identifier()) + 1

    def numeric_type():
        name = tokens.pop(0).upper()
        if name not in {"DOUBLE", "BIGINT", "INTEGER"}:
            raise ValueError
        return name

    try:
        require("SELECT")
        group = None
        if tokens[1] != "(":
            if tokens[0].startswith("'") and tokens[0].endswith("'"):
                tokens.pop(0)  # opaque period label
            else:
                group = column()
            require("AS")
            require("PERIOD")
            require(",")
        operation = tokens.pop(0).upper()
        if operation not in {"SUM", "AVG", "COUNT", "MIN", "MAX"}:
            return None
        require("(")
        cast = None
        if operation == "COUNT" and take("*"):
            metric = None
        elif take("CAST"):
            require("(")
            metric = column()
            require("AS")
            cast = numeric_type()
            require(")")
        else:
            metric = column()
            if take("::"):
                cast = numeric_type()
        require(")")
        if take("AS"):
            identifier()
        require("FROM")
        if identifier() != meta["table"]:
            return None
        if group:
            require("GROUP")
            require("BY")
            if column() != group:
                return None
            if take("ORDER"):
                require("BY")
                if column() != group:
                    return None
                take("ASC")
        take(";")
        return None if tokens else Aggregate(operation, metric, cast, group)
    except (IndexError, ValueError):
        return None


async def _from_actions(lookup, actor, prior, pin, current, query_ref):
    async def read(ref):
        return json.loads((await lookup.memory.artifacts.read(ref, actor)).content)

    actions = await lookup.delivery.repos.actions.list_for_task(prior.id)
    connections = [a for a in actions if a.tool == "data.connect" and a.status == ActionStatus.SUCCEEDED]
    queries = [a for a in actions if a.tool == "data.query"]
    if len(connections) != 1 or not queries or queries[-1].status != ActionStatus.SUCCEEDED:
        return None
    old = (await read(connections[0].result_ref))["data"]
    if (old["sha256"] != pin["sha256"] or old["kind"] != current["kind"]
            or old["columns"] != current["columns"]):
        return None
    receipt = await read(queries[-1].result_ref)
    if receipt["data"]["query_ref"] != query_ref or query_ref not in receipt["artifact_refs"]:
        return None
    args = await read(queries[-1].args_ref)
    evidence = await read(query_ref)
    if (args.get("science") or args.get("full_csv") or args["sql"].strip() != evidence["sql"]
            or evidence.get("source_versions") != {pin["physical"]: pin["sha256"]}):
        return None
    method = aggregate(args["sql"], old)
    if not method:
        return None
    corrected = False
    if (method.cast and len(queries) > 1 and queries[-2].status == ActionStatus.FAILED
            and queries[-2].attempt_id == queries[-1].attempt_id):
        error = (await read(queries[-2].result_ref))["error"]
        failed = await read(queries[-2].args_ref)
        message = error["message"].removeprefix("query failed: ").removeprefix("BinderException: ")
        source_type = old["columns"][method.column - 1]["type"]
        signature = f"'{method.operation}({source_type})'"
        corrected = (error["code"] == "tool_error" and message.startswith("Binder Error: No function matches")
                     and signature.casefold() in message.casefold()
                     and aggregate(failed["sql"], old) == replace(method, cast=None))
    return method.hint(args.get("limit"), corrected)


async def _project_input(dialogue, actor, task):
    if (task.agent_role != AgentRole.MAIN or task.run_lane != RunLane.FOREGROUND or task.subscription_id
            or task.trigger_type != TriggerType.USER or not is_dialogue_analysis(task) or task.actor_id != actor.actor_id
            or no_memory(task.goal) or allowed_time_intents(task.goal) != {"recompute"}):
        return None
    entry, conversation = await dialogue.store.owned_run(actor, task.id)
    body = entry["body"]
    if (conversation["kind"] != "project" or not conversation["project_id"] or body["mode"] != "analysis"
            or entry["position"] <= conversation["cleared"] or task.conversation_id != conversation["id"]
            or len(body["selected"]) != 1 or any(body.get(key) for key in (
                "reply_to", "workflow", "workflow_parent", "feishu_inbound_id", "workspace_snapshot_id",
                "order_refund_origin", "workbook_formula"))):
        return None
    pin = body["selected"][0]
    if pin["id"].startswith("att_") or pin["logical"] != task.subject_ref:
        return None
    return conversation["project_id"], pin


async def project_method(lookup, task, data, *, expected=None):
    """Only return a bounded hint and a private receipt binding, also on replay."""
    flags = lookup.features.get(task.scope_id) if lookup else None
    if (not flags or not flags.analysis_method_reuse or PROFILE_ENV in os.environ
            or not lookup.tool_allowed(task, "memory.read")
            or not data or data.get("kind") not in {"csv", "tsv", "parquet"}
            or not data.get("columns") or len(data["columns"]) > 128):
        return None
    dialogue = getattr(lookup.delivery, "dialogue", None)
    if not dialogue:
        return None
    actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
    try:
        selected = await _project_input(dialogue, actor, task)
        if not selected or selected[1]["sha256"] != data["sha256"]:
            return None
        project, pin = selected
        profile = await dialogue.store.profile(actor)
        if not profile["use_memory"]:
            return None
        now = lookup.memory.clock()
        if expected is None:
            records = await lookup.memory.memories.current(
                task.scope_id, now=now, kinds=[MemoryKind.ANALYSIS], subject_ref=pin["logical"], limit=8)
        else:
            # Replay the original selection, even after newer results displace
            # it. Actual expiry, retraction and access are checked live below.
            records = [await lookup.memory.memories.get(task.scope_id, expected["record"])]
        cutoff = now if expected is None else task.created_at
        for record in records:
            if (record.kind != MemoryKind.ANALYSIS or record.subject_ref != pin["logical"]
                    or record.status != MemoryStatus.CONFIRMED or not record.source_ref.startswith("task:")
                    or not cutoff - MAX_AGE <= record.created_at <= task.created_at):
                continue
            prior = await dialogue.repos.tasks.get(task.scope_id, record.source_ref[5:])
            if (prior.id == task.id or prior.actor_id != task.actor_id or prior.status != TaskStatus.SUCCEEDED
                    or prior.goal.strip() != task.goal.strip()
                    or prior.result_expires_at and prior.result_expires_at <= now):
                continue
            source = await _project_input(dialogue, actor, prior)
            if not source or source[0] != project or source[1]["id"] != pin["id"]:
                continue
            if not await lookup.visible(task, record, None):
                continue
            proof = await verified_result(dialogue.repos, prior, prior.result_ref)
            check = next((c for c in proof.checks if c.id == "analysis_time_evidence"), None) if proof else None
            if not check or check.time_intent != "recompute" or check.memory_refs or len(check.evidence_refs) != 1:
                continue
            hint = await _from_actions(lookup, actor, prior, source[1], data, check.evidence_refs[0])
            if not hint or len(hint) > MAX_HINT:
                continue
            digest = canonical_hash(["aggregate-v1", task.scope_id, task.actor_id, task.id, project, pin["id"],
                                     pin["event"], data["columns"], record.id, record.version,
                                     profile["memory_epoch"], hint])
            binding = {"record": record.id, "digest": digest}
            if expected is None or expected == binding:
                return hint, binding
    except (HarnessError, OSError, KeyError, TypeError, ValueError, duckdb.Error):
        return None
    return None
