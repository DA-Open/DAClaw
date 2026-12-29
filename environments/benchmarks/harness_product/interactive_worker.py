"""Deliver a native simulator decision through an isolated daily Dara turn."""
from contextlib import asynccontextmanager
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.contracts import AssistantStep, CandidateResult, Limits, StepKind
from harness.runtime.models.base import ModelError, estimate_tokens

from .personal_common import new_conversation, product_turn
from .product import ACTION_POLICY
from .session import product_session


LIMITS = Limits(max_model_calls=2, max_tool_calls=1, max_total_tokens=100_000, timeout_sec=180)


def enable_json(model):
    """Keep the selected provider, effort and output limit. Only request a JSON reply."""
    config = getattr(model.adapter, "config", None)
    if config is not None and config.provider == "deepseek":
        model.adapter.config = replace(config, extra_body={**config.extra_body, "response_format": {"type": "json_object"}})


def quota_exhausted(error):
    return any(code in error.message for code in ("insufficient_quota", "credit_balance_exhausted"))


def native_context(context, messages, specs, goal, *, action_only=False):
    """Use the action policy only for ports that delegate the entire reply to the simulator."""
    if context is None:
        return None
    policy = [message for message in context.messages if message["role"] == "system"
              and message.get("kind") is None]
    if action_only:
        if not policy or policy[0] is not context.messages[0]:
            raise ModelError("missing Worker system policy")
        policy[0] = policy[0] | {"content": ACTION_POLICY}
    boundary = {"role": "system", "content": (
        "This is an isolated simulated environment. The Worker handles the outer submit_result and artifact checks. "
        "Return only the native decision in the supplied role, permissions and format. Use the listed actions. "
        "Only simulator feedback confirms execution."
    )}
    wire = [*policy, boundary, *messages]
    if estimate_tokens(wire, specs) >= context.remaining_budget.total_tokens:
        raise ModelError("native transcript exceeds the Worker token budget")
    return context.model_copy(update={"goal": goal, "messages": wire, "tool_specs": specs})


class NativeWorkerModel:
    max_output_tokens = 2048

    def __init__(self, model, guard):
        self.model = model
        self.guard = guard
        self.pending = None
        self.task_id = None
        self.calls = 0
        self.errors = []

    async def next_step(self, context, *, max_output_tokens=None):
        role, view, marker, decide = self.pending or (None,) * 4
        if marker is None or marker not in context.goal or self.task_id not in (None, context.task_id):
            raise ModelError("no authorized native turn for this Worker task")
        self.task_id = context.task_id
        self.guard(role)
        self.calls += 1
        try:
            decision, step = await decide(view, worker_context=context, max_output_tokens=max_output_tokens)
        except ModelError as error:
            exhausted_quota = quota_exhausted(error)
            retryable = error.retryable and not exhausted_quota and context.remaining_budget.model_calls > 1
            self.errors.append({"retryable": error.retryable, "will_retry": retryable, "http_status": error.status_code,
                                "responded": error.details.get("responded"), "quota_exhausted": exhausted_quota})
            raise ModelError("native role model produced no usable response", retryable=retryable,
                             status_code=error.status_code, usage=error.usage,
                             responded=error.details.get("responded")) from None
        return AssistantStep(kind=StepKind.CANDIDATE_RESULT, candidate=CandidateResult(
            summary=json.dumps({"decision": decision}, ensure_ascii=False, allow_nan=False)),
            usage=step.usage, model=step.model, native_ref=step.native_ref)


@asynccontextmanager
async def native_worker(model_name, guard, records, routes, *, max_output_tokens=None, limits=LIMITS):
    model = NativeWorkerModel(model_name, guard)
    if max_output_tokens is not None:
        if type(max_output_tokens) is not int or max_output_tokens <= 0:
            raise ValueError("expected a positive Worker output reservation")
        model.max_output_tokens = max_output_tokens
    with TemporaryDirectory(prefix="native-dara-worker-") as temporary:
        async with product_session(Path(temporary).resolve(), model, limits=limits) as (system, api, observed):
            async def deliver(role, view, decide):
                if model.pending is not None:
                    raise ValueError("native Worker turns must be serial")
                if not isinstance(view.get("messages"), list) or not view["messages"]:
                    raise ValueError("native Worker turn requires its role transcript")
                encoded = json.dumps(view, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
                digest = sha256(encoded).hexdigest()
                marker = f"Simulator turn {digest}"
                text = next((row["content"] for row in reversed(view["messages"])
                             if row["role"] == "user" and row.get("content")), "")
                prompt = marker + "\n" + text[:7500]
                model.pending = (role, view, marker, decide)
                model.task_id, model.calls, model.errors = None, 0, []
                row = {"role": role, "view_sha256": digest, "inline_observation_truncated": len(text) > 7500,
                       "verified": False}
                try:
                    cid = await new_conversation(api, "Native simulation")
                    turn = await product_turn(system, api, cid, prompt, "native-turn")
                    task = turn["task"]
                    reply = turn["reply"]
                    row.update(task_id=task["id"], status=task["status"], result_ref=task["result_ref"],
                               capability=task["effective_capability"], verification=task["verification"],
                               task_error=task["error"], usage=task["usage"],
                               model_measurements=task["model_measurements"])
                    if not turn["verified"] or reply["status"] != "succeeded":
                        raise RuntimeError("Dara Worker did not verify the native decision")
                    body = reply.get("text")
                    if reply.get("preview_truncated"):
                        path = f"/conversations/{cid}/messages/{reply['id']}/artifacts/{task['result_ref']}/view"
                        if reply.get("full_text_url") != path:
                            raise RuntimeError("native decision full-text receipt does not match")
                        body = (await api.get(path)).raise_for_status().content.decode("utf-8")
                    result = json.loads(body)
                    if result.keys() != {"decision"}:
                        raise ValueError("invalid published native decision")
                    row.update(verified=True, decision_sha256=sha256(body.encode()).hexdigest())
                    return result["decision"]
                finally:
                    row.update(adapter_attempts=model.calls, model_errors=model.errors)
                    records.append(row)
                    model.pending = None

            try:
                yield deliver
            finally:
                routes.extend(dict.fromkeys(observed))
