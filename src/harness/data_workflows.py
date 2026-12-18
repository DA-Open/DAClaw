"""Durable continuation of a verified transformation into a project analysis."""
import logging
import re
from pathlib import Path

from . import dialogue_attachments as uploads
from .contracts import Actor, IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, TaskStatus, VersionConflict, new_id
from .dialogue import check_expected_revisions, digest, message_ids
from .dialogue_presentation import redact_text


logger = logging.getLogger(__name__)



_DATA_CONTEXT = re.compile(r"(?:数据|表格?|报告|结果|data|table|analysis)", re.I)
_REPEAT_ACTION = r"(?:重新分析|重跑分析|重做分析|再分析)(?:一下|一遍|一次|一轮)?"
_REPEAT_TARGET = r"(?:(?:刚才|上次|上轮|上一轮|上一次|前一轮|原来)(?:的)?(?:数据|表格?|分析|那份数据|那张表)?)"
_REUSE = re.compile(
    r"^(?:(?:请|麻烦)(?:帮我)?)?(?:"
    + _REPEAT_ACTION + r"(?:\s*" + _REPEAT_TARGET + r")?|(?:用|对|把)?" + _REPEAT_TARGET + r"\s*" + _REPEAT_ACTION
    + r"|re[- ]?analy[sz]e(?: (?:the same|the previous) (?:data|table))?)$", re.I,
)
_PICK = re.compile(r"^(?:请)?(?:重新分析|再分析)(?:一下)?(?:之前|以前|历史)(?:的)?(?:某次|某一份|一份|某份|一条)(?:数据|分析|报告)$")
_REPORT = re.compile(r"(?:上一[轮次]|上[轮次]|刚才|前一轮|前一次).{0,115}(?:多少|总数|平均|总额|总计|数值|比例|数目|几[行条个笔])", re.S)
_NEW_ANALYSIS = re.compile(r"(?:重新|重跑|重算|再算|再跑|重做|当前|最新|更新后)")


def analysis_intent(text):
    phrase = text.strip().rstrip("。！!？?.").strip()
    if _REUSE.fullmatch(phrase):
        return "reuse"
    if _PICK.fullmatch(phrase):
        return "choose"
    if _REPORT.search(phrase) and not _NEW_ANALYSIS.search(phrase):
        return "report"
    return None


class DataWorkflows:
    def __init__(self, dialogue):
        self.dialogue, self.store = dialogue, dialogue.store
        self._after = None

    async def start(self, actor, cid, key, source_ids, transform, analysis, transform_skills, analysis_skills,
                    attachment_ids, *, expected_revisions=None):
        from .dialogue_skills import skill_selection

        conversation = await self.store.get("conversations", cid, actor)
        for aid in attachment_ids:
            file = await uploads.visible(self.dialogue, actor, conversation, aid)
            if file["media"] != "table":
                raise InvalidRequest("a data workflow requires a tabular attachment")
        continuation = {"goal": analysis, "skills": skill_selection(analysis_skills, "analysis")}
        row = await self.dialogue.submit(actor, cid, key, transform, "transform", source_ids, None,
                                         skills=transform_skills, workflow=continuation, attachment_ids=attachment_ids,
                                         expected_revisions=expected_revisions)
        return await self.status(actor, cid, row["task_id"])

    async def status(self, actor, cid, flow_id):
        await self.store.get("conversations", cid, actor)
        row = await self.store.get("workflows", flow_id, actor)
        if row["conversation_id"] != cid:
            raise NotFound("workflow not found")
        task = await self.dialogue.tasks.get(actor.scope_id, row["transform_task_id"])
        await self.dialogue.check_task(actor, task)
        entry = await self.store.run_entry(task.id)
        result = {"id": row["id"], "phase": row["phase"], "transform_task_id": task.id,
                  "analysis_goal": row["analysis_goal"],
                  "transform_status": task.status, "transform_result_ref": task.result_ref,
                  "analysis_task_id": row["analysis_task_id"], "source_id": row["source_id"],
                  "version_event": row["version_event"], "error": row["error"]}
        if entry and entry["body"].get("reused_from_message_id"):
            result["reused_from_message_id"] = entry["body"]["reused_from_message_id"]
        if task.error:
            result["transform_error"] = {"code": task.error.code, "message": redact_text(task.error.message)}
        if row["source_id"] and row["source_id"].startswith("att_"):
            result.update(attachment_id=row["source_id"], source_id=None)
        if result["analysis_task_id"]:
            child = await self.dialogue.tasks.get(actor.scope_id, result["analysis_task_id"])
            await self.dialogue.check_task(actor, child)
            result.update(analysis_status=child.status, analysis_result_ref=child.result_ref)
            if child.error:
                result["analysis_error"] = {"code": child.error.code, "message": redact_text(child.error.message)}
            if child.status.terminal:
                result["phase"] = child.status
        elif task.status.terminal and task.status != TaskStatus.SUCCEEDED:
            result["phase"] = task.status
        return result

    async def restart(self, actor, cid, flow_id, key, *, analysis_only=False):
        status = await self.status(actor, cid, flow_id)
        if analysis_only and status["analysis_task_id"]:
            return await self.restart_analysis(actor, cid, flow_id, key, status)
        if analysis_only:
            raise InvalidTransition("整理尚未完成，请选择用原表重跑。")
        if status["phase"] not in {"failed", "cancelled"}:
            raise InvalidTransition("只有已经失败或取消的工作流可以重跑。")
        conversation = await self.store.get("conversations", cid, actor)
        entry = await self.store.run_entry(status["transform_task_id"])
        if entry is None:
            raise NotFound("original workflow input not found")
        original = await self.dialogue.parent(actor, conversation, message_ids(entry)[0])
        body = original["body"]
        if body.get("order_refunds"):
            raise InvalidTransition("此核算需重新确认两个月份、四张表和口径。")
        if not await self.dialogue.permitted(actor, conversation, body, current=True):
            raise InvalidTransition("原输入已变化或不可用，请在对话中选择当前可读的表格。")
        source_ids = [pin["id"] for pin in body["selected"] if not pin["id"].startswith("att_")]
        restart_key = "workflow-restart:" + digest([flow_id, key])
        if body.get("reuse_origin"):
            entry = await self.reuse(actor, cid, restart_key, body["reuse_text"],
                                     body["reused_from_message_id"], explicit=True)
            return await self.status(actor, cid, entry["task_id"])
        return await self.start(actor, cid, restart_key, source_ids, body["text"], body["workflow"]["goal"],
                                body.get("skills"), body["workflow"].get("skills"), body.get("attachments", []))

    async def restart_analysis(self, actor, cid, flow_id, key, status):
        child = await self.store.run_entry(status["analysis_task_id"])
        if not child or child["body"].get("workflow_parent") != flow_id:
            raise NotFound("original workflow analysis not found")
        retry_key = "workflow-analysis-retry:" + digest([flow_id, key])
        if retry_key in child["body"].get("retry_keys", {}):
            return status
        if status["phase"] not in {"failed", "cancelled"}:
            raise InvalidTransition("只有已经失败或取消的分析可以重跑。")
        conversation = await self.store.get("conversations", cid, actor)
        body = child["body"]
        if not await self.dialogue.permitted(actor, conversation, body, current=True):
            raise InvalidTransition("原输入已变化或不可用，请在对话中选择当前可读的表格。")
        task = await self.dialogue.prepare(actor, conversation, "dialogue:" + retry_key, body)
        await self.store.retry(actor, cid, child["id"], retry_key, task, workflow_id=flow_id)
        return await self.status(actor, cid, flow_id)


    async def _reuse_origin(self, actor, conversation, reply_to):
        if reply_to:
            row = await self.dialogue.parent(actor, conversation, reply_to)
            if row["kind"] != "turn":
                return None
            if owner := row["body"].get("workflow_parent"):
                original = await self.store.run_entry(owner)
                if original is None:
                    raise NotFound("原始分析输入已不可用。")
                row = await self.dialogue.parent(actor, conversation, message_ids(original)[0])
            body = row["body"]
            if not body.get("selected") or (not body.get("workflow") and body["mode"] != "analysis"):
                return None
            return row
        async with self.store.transaction() as tx:
            latest = await tx.owned("conversations", conversation["id"], actor)
            rows = await tx.analysis_inputs(latest, 1)
        return rows[0] if rows else None

    async def reuse_candidates(self, actor, cid, *, include_revisions=False):
        async with self.store.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor)
            rows = await tx.analysis_inputs(conversation, 6)
        results = []
        for row in rows:
            if row["body"].get("order_refunds"):
                continue
            if not await self.dialogue.permitted(actor, conversation, row["body"], current=True):
                continue
            names = []
            for pin in row["body"]["selected"]:
                name = pin.get("name")
                if not name and pin["id"].startswith("att_"):
                    file = await self.store.lookup("attachments", pin["id"])
                    name = file["name"] if file else None
                names.append({"name": name or Path(pin["logical"]).name, "revision": pin["revision"]})
            candidate = {"message_id": message_ids(row)[0], "inputs": names}
            if include_revisions:
                candidate["expected_revisions"] = {pin["id"]: pin["revision"] for pin in row["body"]["selected"]}
            results.append(candidate)
        return results

    async def reuse(self, actor, cid, key, text, reply_to, *, explicit=False, expected_revisions=None):
        conversation = await self.store.get("conversations", cid, actor)
        request = ["reuse-analysis", text, reply_to]
        if expected_revisions is not None:
            request.append({"expected_revisions": expected_revisions})
        identity = digest(request)
        async with self.store.transaction() as tx:
            recorded = await tx.rows("entries", {"conversation_id": cid, "kind": "turn", "key": key}, limit=1)
        if recorded:
            row = recorded[0]
            earlier = row["body"].get("reuse_request")
            if earlier is None and not explicit:
                return None
            if earlier != identity:
                raise IdempotencyConflict("此发送已用于另一条消息，请重新提交。")
            await self.dialogue.parent(actor, conversation, message_ids(row)[0])
            return row
        try:
            origin = await self._reuse_origin(actor, conversation, reply_to)
        except NotFound:
            raise InvalidTransition("原分析消息或数据不可用，请重新选择当前可读的表格。") from None
        if origin is None:
            if explicit or reply_to or _DATA_CONTEXT.search(text):
                raise InvalidTransition("没有找到可复用的分析，请添加数据表或引用一条分析消息。")
            return None
        original = origin["body"]
        if original.get("order_refunds"):
            raise InvalidTransition("请从核算入口重新确认月份、表和口径。")
        pins = original["selected"]
        check_expected_revisions(pins, expected_revisions)
        if not await self.dialogue.permitted(actor, conversation, original, current=True):
            if expected_revisions is not None and await self.dialogue.permitted(actor, conversation, original):
                raise VersionConflict("原分析输入的版本已变化，请重新选择当前可读的表格。")
            raise InvalidTransition("原分析输入的版本已变化或已撤权，请重新选择当前可读的表格。")
        if original.get("workflow"):
            flow = await self.store.get("workflows", origin["task_id"], actor)
            run = await self.dialogue.tasks.get(actor.scope_id, flow["analysis_task_id"] or origin["task_id"])
            finished = run.status.terminal and (flow["analysis_task_id"] or run.status != TaskStatus.SUCCEEDED)
            finished = finished or flow["phase"] in {"failed", "cancelled"}
            transform, continuation = original["text"], original["workflow"]
            skills = original.get("skills")
        else:
            previous = await self.dialogue.tasks.get(actor.scope_id, origin["task_id"])
            finished = previous.status.terminal
            transform = "按原分析问题整理这些已选数据表。保留所需字段和原始值，仅使用可核实的关系。分析问题：" + original["text"]
            continuation = {"goal": original["text"], "skills": original.get("skills")}
            skills = None
        if not finished:
            raise InvalidTransition("上一次分析仍在运行，请等待该轮完成后再重新分析。")
        attachments = [pin["id"] for pin in pins if pin["id"].startswith("att_")]
        body = {"text": transform, "mode": "transform", "reply_to": None, "sources": pins, "selected": pins,
                "notices": [], "attachments": attachments, "workflow": continuation, "skills": skills,
                "request_hash": identity, "reuse_request": identity, "reuse_origin": origin["id"], "reuse_text": text,
                "reused_from_message_id": message_ids(origin)[0]}
        task = await self.dialogue.prepare(actor, conversation, "dialogue:" + digest([cid, key]), body)
        accepted = await self.store.accept(actor, cid, key, body, task, workspace_waits=self.dialogue.workspace_waits,
                                           check_versions=True)
        if accepted["task_id"] != task.id:
            await self.dialogue.parent(actor, conversation, message_ids(accepted)[0])
        return accepted

    async def report_reference(self, actor, cid, key):
        async with self.store.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor)
            recorded = await tx.rows("entries", {"conversation_id": cid, "kind": "turn", "key": key}, limit=1)
            if recorded:
                body = recorded[0]["body"]
                return body["reply_to"] if body.get("auto_report") else None
            report = await tx.latest_analysis_report(conversation)
            if report is None:
                if await tx.analysis_inputs(conversation, 1):
                    raise InvalidTransition("还没有可读取的已核验分析结果，可打开原任务查看状态。")
                return None
        message_id = message_ids(report)[1]
        try:
            await self.dialogue.parent(actor, conversation, message_id)
            task = await self.dialogue.tasks.get(actor.scope_id, report["task_id"])
            answer, _ = await self.dialogue.display_answer(actor, conversation, message_id, task)
        except NotFound:
            raise InvalidTransition("最近一份已核验分析已不可读取，请选择仍有权限的分析记录。") from None
        if not answer:
            raise InvalidTransition("最近一份已核验分析没有可读取的正文，可打开原任务查看状态。")
        return message_id


    async def advance_ready(self):
        async with self.store.transaction() as tx:
            rows = await tx.finished_transforms(50, self._after)
        # Cycle past transiently failing rows even when more than one page is ready.
        self._after = rows[-1]["id"] if len(rows) == 50 else None
        for row in rows:
            try:
                await self._advance(row)
            except Exception:
                logger.exception("Could not advance data workflow %s; will retry", row["id"])

    async def _advance(self, row):
        actor = Actor(actor_id=row["actor_id"], scope_id=row["scope_id"])
        try:
            task = await self.dialogue.tasks.get(actor.scope_id, row["transform_task_id"])
            if task.status != TaskStatus.SUCCEEDED:
                updates = {"phase": task.status.value, "error": "upstream_transform_" + task.status.value}
            else:
                updates = await self.continue_analysis(actor, task, row)
        except (IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, PermissionError) as exc:
            updates = {"phase": "failed", "error": str(exc)}
        async with self.store.transaction() as tx:
            latest = await tx.get("workflows", row["id"], lock=True)
            if latest["phase"] == "transforming":
                await tx.update("workflows", row["id"], updates)

    async def continue_analysis(self, actor, task, flow):
        cid = flow["conversation_id"]
        conversation = await self.store.get("conversations", cid, actor)
        await self.dialogue.check_task(actor, task)
        parent = await self.store.run_entry(task.id)
        key = "workflow-analysis:" + task.id
        # A prior scheduler may have committed the child just before a restart.
        async with self.store.transaction() as tx:
            children = await tx.rows("entries", {"conversation_id": cid, "kind": "turn", "key": key})
        if children:
            child = children[0]
            if child["body"].get("workflow_parent") != task.id:
                raise InvalidTransition("workflow continuation key is already in use")
        else:
            try:
                receipt = await self.dialogue.transform._verified_receipt(task, task.result_ref, active_attempt=False)
            except ValueError as exc:
                raise InvalidTransition("the verified transformation receipt is unavailable") from exc
            logical = receipt.subject_ref
            event = await self.dialogue.source_version(actor, logical, foreground=True)
            if (event.payload.get("lineage", {}).get("run_key") != receipt.payload["lineage"]["run_key"]
                    or event.payload["sha256"] != receipt.payload["output"]["sha256"]):
                raise InvalidTransition("the published transformation has been superseded")
            if await self.dialogue.foreground_transform_status(actor, logical):
                raise InvalidTransition("the selected source has an unresolved upstream transformation")
            private = any(pin["id"].startswith("att_") for pin in parent["body"]["selected"])
            output = self.output_binding(actor, conversation, event, task, private)
            pin = {"id": output["id"], "physical": event.payload["version_path"], "logical": logical,
                   "event": event.id, "revision": event.seq}
            body = {"text": flow["analysis_goal"], "reply_to": message_ids(parent)[-1], "mode": "analysis",
                    "selected": [pin], "sources": [*parent["body"]["sources"], pin],
                    "notices": parent["body"]["notices"], "workflow_parent": task.id,
                    "request_hash": digest(["analysis of published version", task.id, event.id])}
            if job := parent["body"].get("order_refunds"):
                body["order_refund_origin"] = {"task_id": task.id, "snapshot_id": job["policy_snapshot_id"]}
            selection = parent["body"]["workflow"]["skills"]
            if selection is not None:
                body["skills"] = selection
            analysis = await self.dialogue.prepare(actor, conversation, "dialogue:" + digest([cid, key]), body)
            child = await self.store.accept(actor, cid, key, body, analysis, output_binding=output)
        pin, = child["body"]["selected"]
        return {"phase": "analyzing", "source_id": pin["id"], "version_event": pin["event"],
                "analysis_task_id": child["task_id"]}

    @staticmethod
    def output_binding(actor, conversation, event, task, private):
        if conversation["project_id"] and not private:
            return {"id": new_id("source"), "project_id": conversation["project_id"],
                    "path": event.subject_ref, "active": True}
        aid = "att_" + digest(["derived", task.id, event.id])
        return {"id": aid, "scope_id": actor.scope_id, "actor_id": actor.actor_id, "ready": True,
                "target": "conversations", "target_id": conversation["id"], "cleared": conversation["cleared"],
                "media": "table", "name": Path(event.subject_ref).name, "logical": event.subject_ref,
                "physical": event.payload["version_path"], "event": event.id, "revision": event.seq,
                "digest": event.payload["sha256"], "size": event.payload["size_bytes"]}
