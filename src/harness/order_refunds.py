"""Admit approved reconciliation inputs and expose the verified method."""

import csv
from decimal import Decimal
import io
import json
import os
from pathlib import Path

from .contracts import (
    Acceptance, Actor, AgentRole, CandidateResult, ErrorCode, HarnessError, IdempotencyConflict, InvalidRequest,
    InvalidTransition, NotFound, RunLane, TaskError, TaskOrigin, TaskOutcome, TaskRequest, TaskStatus, ToolCall,
    ToolStatus, TriggerType, VerificationStatus,
)
from .delivery.service import verified_result
from .dialogue import MAIN_PROFILE, check_expected_revisions, digest
from .order_refunds_recipe import GOAL, MAX_INPUT_BYTES, OUTPUT_MODEL, RECIPE, OrderRefundRequest, aliases, policy_evidence
from .personal.transform_types import ORDER_REFUND_CAPABILITY, TRANSFORM_TOOL, TransformArguments
from .workspace_pages import claimed_reconciliation_sources


def enabled(dialogue, actor):
    pages = dialogue.workspace_pages
    return bool(os.environ.get("DARAOS_HARNESS_ORDER_REFUNDS") == "1" and pages and pages.enabled(actor)
                and dialogue.transform.versions is not None and dialogue.delivery.policy.check_tool(
                    TRANSFORM_TOOL, scope_id=actor.scope_id, role=AgentRole.MAIN,
                    tool_policy_ref="main_tools@1", capability_ref=ORDER_REFUND_CAPABILITY,
                ).allowed)


def _require(dialogue, actor):
    if not enabled(dialogue, actor):
        raise NotFound("项目订单和退款核算尚未启用。")


def _request_key(key):
    return "reconcile:" + digest(key)


def _policy(sources):
    try:
        return policy_evidence(sources)
    except ValueError as exc:
        raise InvalidTransition(str(exc)) from None


async def claim(tx, actor, conversation, body, snapshot_key, task, pages):
    job = body["order_refunds"]
    if method_id := job.get("method_id"):
        row = await tx.owned("project_methods", method_id, actor, lock=True)
        spec = row["spec"]
        if row["project_id"] != conversation["project_id"] or spec.get("recipe") != RECIPE or spec.get("columns") != job["columns"]:
            raise InvalidTransition("当前列映射与已保存方法不一致，请重新核对。")
    await pages.claim(tx, actor, conversation, job["policy_snapshot_id"], snapshot_key, task)


async def submit(dialogue, actor, cid, key, request):
    _require(dialogue, actor)
    if request.method_id and not getattr(dialogue.tasks._config, "project_methods", False):
        raise NotFound("项目分析方法不可用。")
    conversation = await dialogue.store.get("conversations", cid, actor)
    if conversation["kind"] != "project":
        raise NotFound("请在已授权的本机项目会话中提交核算。")
    selection = request.version_selection()
    job = request.model_dump(mode="json")
    job["months"].sort()
    job["inputs"].sort(key=lambda row: (row["month"], row["role"]))
    fingerprint = digest([RECIPE, job])
    entry_key = _request_key(key)
    async with dialogue.store.transaction() as tx:
        existing = await tx.message_by_key(cid, entry_key)
    if existing is not None:
        if existing["body"]["request_hash"] != fingerprint:
            raise IdempotencyConflict("此操作已用于其他核算输入。")
        return await dialogue.workflows.status(actor, cid, existing["task_id"])
    pins = await dialogue.source_pins(actor, conversation, list(selection))
    check_expected_revisions(pins, selection)
    if len({pin["logical"] for pin in pins}) != 4:
        raise InvalidRequest("每张表必须对应不同的项目源。")
    for pin in pins:
        version = await dialogue.repos.subscriptions.event(actor.scope_id, pin["event"])
        if Path(pin["physical"]).suffix.lower() != ".csv" or version.payload["size_bytes"] > MAX_INPUT_BYTES:
            raise InvalidRequest("每份输入必须是不超过 4 MiB 的已发布 CSV。")
    sources = await dialogue.workspace_pages.reconciliation_draft(
        actor, conversation, request.policy_snapshot_id, key=key, goal=GOAL,
    )
    policy = _policy(sources)
    presentation = ("用表格呈现每个月份的订单金额、退款金额、净额和关联基数。"
                    if request.output == "table" else "用简洁文字比较两个月份的订单金额、退款金额和净额。")
    continuation = {"goal": presentation + "仅依据已验证核算表。说明实际数值变化，资料不足时不要推断原因。", "skills": None}
    body = {"text": GOAL, "mode": "transform", "reply_to": None, "sources": pins, "selected": pins, "notices": [],
            "request_hash": fingerprint, "workflow": continuation, "order_refunds": job, "order_refund_policy": policy}
    durable_key = "dialogue:" + digest([cid, entry_key])
    task = dialogue.tasks.prepare(TaskRequest(
        request_key=durable_key, goal=GOAL, capability_ref=ORDER_REFUND_CAPABILITY,
        limits=dialogue.tasks._config.default_limits, acceptance=Acceptance(required_artifacts=["transform_manifest"]),
        input_refs=[ref for pin in pins for ref in (f"file:{pin['physical']}", f"dataset-version:{pin['event']}")],
        subject_ref=pins[0]["logical"], conversation_id=cid,
    ), actor, TaskOrigin(agent_role=AgentRole.MAIN, agent_profile_ref=MAIN_PROFILE, run_lane=RunLane.FOREGROUND,
                         trigger_type=TriggerType.USER, trigger_ref=durable_key))
    row = await dialogue.store.accept(actor, cid, entry_key, body, task, workspace_waits=dialogue.workspace_waits,
                                      workspace_pages=dialogue.workspace_pages, check_versions=True, workspace_snapshot_key=key)
    return await dialogue.workflows.status(actor, cid, row["task_id"])


async def plan_for(transform, task):
    actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
    store = transform.repos.dialogue
    async with store.transaction() as tx:
        conv = await tx.owned("conversations", task.conversation_id, actor)
        run = await tx.get("runs", task.id)
        entry = await tx.get("entries", run["entry_id"]) if run else None
        if (not entry or entry["task_id"] != task.id or entry["position"] <= conv["cleared"]
                or not entry["body"].get("order_refunds")):
            raise NotFound("此任务没有已确认的核算计划。")
        await store._check_inputs(tx, conv, entry["body"])
    body = entry["body"]
    plan = OrderRefundRequest.model_validate(body["order_refunds"])
    sources = await claimed_reconciliation_sources(store, actor, task, plan.policy_snapshot_id, transform.clock())
    if _policy(sources) != body["order_refund_policy"]:
        raise InvalidTransition("口径证明与已确认版本不一致。")
    arguments = TransformArguments.model_validate({
        "sources": aliases(plan, body["selected"]),
        "output_model": OUTPUT_MODEL,
        "models": [{"name": OUTPUT_MODEL, "layer": "fct", "sql": "SELECT * FROM source('orders_1')"}],
    })
    pins = {pin["id"]: pin for pin in body["selected"]}
    manifest = {k: body["order_refunds"][k] for k in ("months", "columns", "output")} | {
        "recipe": RECIPE, "policy": body["order_refund_policy"],
        "inputs": [item | {k: pins[item["source_id"]][k] for k in ("name", "event", "sha256")}
                   for item in body["order_refunds"]["inputs"]],
    }
    return arguments, manifest


async def verified_method(dialogue, actor, cid, flow_id):
    _require(dialogue, actor)
    workflow = await dialogue.workflows.status(actor, cid, flow_id)
    task = await dialogue.tasks.get(actor.scope_id, workflow["transform_task_id"])
    if task.capability_ref != ORDER_REFUND_CAPABILITY:
        raise NotFound("此工作流没有订单和退款核算方法。")
    if (task.status != TaskStatus.SUCCEEDED or not task.result_ref
            or not await verified_result(dialogue.repos, task, task.result_ref)):
        raise InvalidTransition("核算尚未取得有效的验证结果。")
    manifest = await dialogue.transform._json(task.scope_id, actor.actor_id, task.result_ref)
    recipe = manifest.get("order_refunds")
    if not recipe or recipe["recipe"] != RECIPE:
        raise NotFound("核算方法及其验证清单不可用。")
    return recipe | {"verified_result_ref": task.result_ref, "flow_id": flow_id}


def _annotated(row, index, column, query_id):
    value = row[column]
    proof = json.dumps({"label": column, "query_ref": query_id, "column": column, "row": index, "period": row["period"]})
    return f"{value}<!-- da-ref: {proof} -->"


def _report(rows, query_id, *, as_table):
    columns = ("gross_amount", "refund_amount", "net_amount", "order_rows", "refund_rows", "matched_orders", "max_refunds")
    labels = ("订单金额", "退款金额", "净额", "订单记录", "退款记录", "关联订单", "单订单最多退款")
    body = []
    if as_table:
        body += ["| 月份 | " + " | ".join(labels) + " |", "| " + " | ".join(["---"] * (len(labels) + 1)) + " |"]
    for index, row in enumerate(rows):
        values = [_annotated(row, index, column, query_id) for column in columns]
        if as_table:
            body.append("| " + " | ".join([row["period"], *values]) + " |")
        else:
            body.append(row["period"] + "：" + "，".join(f"{label} {value}" for label, value in zip(labels, values, strict=True)) + "。")
    a, b = (Decimal(row["net_amount"]) for row in rows)
    direction = "上升" if b > a else "下降" if b < a else "持平"
    body.append(f"后一个确认月份的净额{direction}。现有记录无法确认变化原因。")
    return "## Question\n" + GOAL + "\n\n## Answer\n" + "\n".join(body) + "\n\n## Evidence\n已验证的项目核算表。"


async def present(dialogue, transform, task, execution):
    """Build the DA explanation from actual query evidence and run the normal Verifier."""
    actor = execution.actor
    try:
        await dialogue.task_guard(task)
        entry = await dialogue.store.run_entry(task.id)
        origin = entry["body"]["order_refund_origin"]
        parent = await dialogue.store.run_entry(origin["task_id"])
        selected, = entry["body"]["selected"]
        plan = parent["body"]["order_refunds"]
        connected = await transform.gateway.invoke(execution, ToolCall(
            tool="data.connect", args={"path": selected["physical"], "name": "reconciled"}, logical_key="reconciled-table",
        ))
        if connected.status != ToolStatus.SUCCEEDED:
            return _failed(connected.error)
        query = await transform.gateway.invoke(execution, ToolCall(
            tool="data.query", logical_key="reconciled-evidence",
            args={"sql": "SELECT month AS period, gross_amount, refund_amount, net_amount, order_rows, "
                         "refund_rows, matched_orders, max_refunds FROM reconciled ORDER BY period"},
        ))
        if query.status != ToolStatus.SUCCEEDED:
            return _failed(query.error)
        query_id, csv_id = query.artifact_refs
        csv_data = await transform.artifacts.read(csv_id, actor)
        rows = list(csv.DictReader(io.StringIO(csv_data.content.decode("utf-8"))))
        if [row.get("period") for row in rows] != sorted(plan["months"]):
            return _failed()
        output = await transform.gateway.invoke(execution, ToolCall(
            tool="artifacts.write", logical_key="reconciled-report",
            args={"name": "analysis", "media_type": "text/markdown",
                  "content": _report(rows, query_id, as_table=plan["output"] == "table")},
        ))
        if output.status != ToolStatus.SUCCEEDED:
            return _failed(output.error)
        artifact, = output.artifact_refs
        verdict = await transform.verifier.verify(CandidateResult(
            summary="已呈现两个确认月份的核算结果。", artifact_refs={"analysis": artifact},
            evidence_refs=[query_id], time_intent="recompute",
        ), task)
        if verdict.status != VerificationStatus.PASSED:
            return _failed(verification_ref=verdict.id)
        return TaskOutcome(status=TaskStatus.SUCCEEDED, result_ref=verdict.result_ref, verification_ref=verdict.id,
                           artifact_refs=[verdict.result_ref])
    except (HarnessError, ValueError, KeyError, ArithmeticError):
        return _failed()


def _failed(error=None, *, verification_ref=None):
    return TaskOutcome(status=TaskStatus.FAILED, verification_ref=verification_ref, error=error or TaskError(
        code=ErrorCode.VERIFICATION_FAILED, message="无法从核算表生成通过验证的说明。",
    ))
