"""The V5 submit window can discard stale budget notices only, never evidence."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from harness.contracts import (
    Acceptance, AgentRole, ErrorCode, EventType, ExecutionContext, FeatureFlags, Limits, RemainingBudget,
    Usage, UsageKind,
)
from harness.runtime import context_sizes, messages as msg
from harness.runtime.budget import MIN_OUTPUT_TOKENS
from harness.runtime.models import ModelError
from harness.tools.connectors import ARTIFACTS_WRITE, DATA_CONNECT, DATA_QUERY
from ..fakes import ACTOR, MAIN_PROFILE
from .test_model_adapters import bundle
from .test_repositories import T0, claimed, make_task
from .test_runner import Harness

TOOLS = [DATA_CONNECT, DATA_QUERY, ARTIFACTS_WRITE]
SUBMIT = msg.ANALYSIS_SUBMIT_RESULT_SPEC
REF = "art_" + "a" * 32
MEMORY = "memory:mem_" + "b" * 32 + "@2"


def history(intent):
    path = "folder/" + "s" * 185 + "/frozen.csv"
    log = [msg.system("Check periods and source versions."), msg.user("Inspect " + path),
           msg.user("Use the original units.", kind="additional_input")]

    def turn(key, name, args, receipt):
        part = msg.ToolCallPart(id=key, name=name, args=args)
        log.append(msg.Message(role="assistant", tool_calls=[part]).to_dict())
        log.append(msg.tool_result(key, name, "status: succeeded\n" + receipt))

    if intent != "recompute":
        turn("past", "memory.read", {"ref": MEMORY},
             f"{MEMORY} archived_at 2030-10-01 query_source_versions " + "d" * 64 + " period 2028-12")
    if intent != "historical":
        turn("connect", "data.connect", {"path": path, "name": "items"}, "frozen revision 91")
        turn("query", "data.query", {"sql": "SELECT period, units FROM items"},
             "query_ref: art_" + "c" * 32 + "\n| 2031-04 | 19 |")
    turn("write", "artifacts.write", {"name": "analysis", "content": "Synthetic text."},
         f"wrote artifact 'analysis' as {REF} (15 bytes)")
    return log


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["historical", "compare", "recompute"])
@pytest.mark.parametrize("spare", [40, -1])
async def test_v5_preserves_evidence_or_does_not_dispatch(intent, spare):
    # No scored answer is supplied: stop at dispatch and inspect the real request.
    h = Harness([ModelError("stop at the model boundary")])
    h.runner._features = {ACTOR.scope_id: FeatureFlags(main_memory_lookup=True)}
    task, lease = await claimed(h.repos, capability_ref="data_analysis@5", limits=Limits(max_total_tokens=24000))
    h.task = task
    execution = ExecutionContext(lease=lease, actor=ACTOR, agent_role=AgentRole.MAIN, run_lane=task.run_lane)
    keep = history(intent)
    messages = deepcopy(keep)
    messages.insert(3, msg.user("[budget] Previous work notice.", kind="budget_reminder"))
    context = bundle(messages, TOOLS).model_copy(update={"task_id": task.id})
    remaining = context_sizes.measure(keep, [SUBMIT]).est_tokens + MIN_OUTPUT_TOKENS + spare
    prior = Usage(model_calls=1, input_tokens=task.limits.max_total_tokens - remaining)
    await h.repos.usage.reserve(task.id, lease.attempt_id, "prior", UsageKind.MODEL, prior, T0)
    await h.repos.usage.settle("prior", prior, T0)
    outcome = await h.runner.run(context, MAIN_PROFILE, execution)
    assert not await h.repos.usage.open_reservations(task.id)
    assert await h.usage() == prior
    if spare < 0:
        assert not h.model.calls and outcome.error.code == ErrorCode.BUDGET_EXHAUSTED
        return
    sent, = h.model.calls
    assert sent.tool_specs == [SUBMIT]
    assert sent.messages[:-1] == keep and sent.messages[-1]["kind"] == "budget_reminder"
    assert "submit_result" in sent.messages[-1]["content"]
    reminder, = await h.events(EventType.BUDGET_REMINDER)
    assert reminder.payload["text"] == sent.messages[-1]["content"]
    assert sent.remaining_budget.total_tokens == remaining
    size = context_sizes.measure(sent.messages, sent.tool_specs).est_tokens
    assert h.model.max_tokens_seen == [remaining - size] and remaining - size >= MIN_OUTPUT_TOKENS
    assert context.messages == messages


@pytest.mark.parametrize("case", ["rejected", "checkpoint", "error", "coverage", "missing", "ample"])
def test_no_new_shortcut_after_rejection_resume_or_incomplete_write(case):
    h = Harness([])
    task = make_task(capability_ref="data_analysis@5")
    messages = history("compare")
    messages.insert(3, msg.user("[budget] Previous work notice.", kind="budget_reminder"))
    if case == "error":
        messages[-1]["is_error"] = True
    elif case == "coverage":
        messages[-1]["content"] += "\n[report_coverage] missing a question"
    elif case == "missing":
        task = task.model_copy(update={"acceptance": Acceptance(required_artifacts=["analysis", "chart"])})
    original = deepcopy(messages)
    run = SimpleNamespace(messages=messages, tools=TOOLS, model=h.model,
                          analysis_rejected=object() if case == "rejected" else None,
                          context=SimpleNamespace(checkpoint=object() if case == "checkpoint" else None))
    available = context_sizes.measure(messages, [SUBMIT]).est_tokens + MIN_OUTPUT_TOKENS + 20
    used = 0 if case == "ample" else task.limits.max_total_tokens - available
    remaining = RemainingBudget.compute(task.limits, Usage(input_tokens=used), 0)
    _, wrap, _ = h.runner._analysis_budget(task, run, remaining, SUBMIT)
    assert not wrap and run.messages == original
