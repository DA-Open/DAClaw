"""No grader inputs. The scripted author chooses whether to read and submit."""
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product.longmem_read import FactReadNotice, _observations
from environments.benchmarks.harness_product.personal_m1 import _replay_case
from environments.benchmarks.harness_product.personal_m1_inputs import EvaluationQuestion, ReplayCase
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime import context_sizes, messages
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


REF = "memory:mem_" + "a" * 32 + "@1"
OTHER = "memory:mem_" + "b" * 32 + "@1"
ROW = dict(kind="fact", next="read_fact_for_evidence", ref=REF, title=OTHER)


def catalog(*rows):
    return messages.tool_result("s", "dialogue.search_facts", "status: succeeded\n" + json.dumps(rows))


@pytest.mark.parametrize("history,reason", [
    ([catalog()], "empty"),
    ([catalog(dict(kind="fact", title=REF, next="ask_user_to_choose"))], "choice"),
    ([catalog(ROW), catalog(dict(ROW, next="ask_user_to_choose"))], "choice"),
    ([catalog(dict(ROW, scope="recent_context_only"))], "excluded"),
    ([catalog(dict(ROW, ref=OTHER))], "excluded"),
    ([dict(catalog(ROW), content="status: succeeded\n[{")], "excluded"),
    ([dict(catalog(ROW), is_error=True)], "excluded"),
    ([catalog(ROW), messages.tool_result("r", "dialogue.read_fact", "status: succeeded\nprivate")], "reads"),
    ([catalog(ROW), messages.tool_result("r", "dialogue.read_fact", "retracted", is_error=True)], "read_errors"),
])
def test_only_explicit_current_readable_hits(history, reason):
    counts, eligible = _observations(history, {REF})
    assert not eligible and counts[reason] == 1
    assert all(type(v) is int for v in counts.values())


def test_title_cannot_authorize_another_record_and_multiple_records_need_no_nudge():
    counts, eligible = _observations([catalog(ROW)], {REF, OTHER})
    assert counts["readable"] == 1 and eligible
    counts, eligible = _observations([catalog(ROW), catalog(dict(ROW, ref=OTHER))], {REF, OTHER})
    assert counts["readable"] == 2 and not eligible


@pytest.mark.parametrize("override", [dict(model_calls=1), dict(tool_calls=0), dict(total_tokens=1000), dict(seconds=0)])
def test_skip_when_no_room_for_read_and_answer(override):
    notice = FactReadNotice(ScriptedModelAdapter())
    left = dict(model_calls=3, tool_calls=2, total_tokens=120000, seconds=60)
    spec = messages.SUBMIT_RESULT_SPEC.model_copy(update={"name": "dialogue.read_fact"})
    context = SimpleNamespace(remaining_budget=SimpleNamespace(**(left | override)), tool_specs=[spec], messages=[])
    assert not notice._room(context, 1024)


@pytest.mark.asyncio
async def test_compression_removing_search_does_not_split_a_later_tool_batch():
    captured = []

    async def record(ctx, **kwargs):
        captured.append(ctx.messages)

    notice = FactReadNotice(SimpleNamespace(next_step=record, max_output_tokens=1024))
    notice.prefix = [catalog(ROW)]
    history = [{"role": "assistant", "tool_calls": [{"id": "other"}]},
               messages.tool_result("other", "dialogue.read_fact", "status: succeeded\nbody")]
    await notice.next_step(SimpleNamespace(messages=history))
    assert captured == [history] and notice.counts["reminders"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cap,indexed,accept", [(3, True, True), (2, True, False), (3, True, False), (3, False, False)])
async def test_author_uses_only_product_tools_and_existing_calls(tmp_path, cap, indexed, accept):
    question = "Which orchard key did I use on 2024-03-12?"
    case = ReplayCase("synthetic", "timeline", (
        "Historical session 1, 2024/03/12 (Tue) 09:16.\nUser: Orchard key = alpha.",
    ), (EvaluationQuestion("q", question, "SECRET_GRADE", "timeline"),))
    hinted = indexed and cap == 3

    def follow(ctx):
        notices = [m for m in ctx.messages if m.get("kind") == "memory_read_reminder"]
        assert len(notices) == int(hinted)
        assert all(m["role"] == "system" for m in notices)
        if not accept:
            return result_step("Insufficient evidence.")
        tool, = [m for m in ctx.messages if m.get("name") == "dialogue.search_facts"]
        row, = json.loads(tool["content"].splitlines()[1])
        assert row["next"] == "read_fact_for_evidence"
        return tool_step(("dialogue.read_fact", {"ref": row["ref"]}))

    def answer(ctx):
        assert any(m.get("name") == "dialogue.read_fact" and "alpha" in m["content"] for m in ctx.messages)
        assert ctx.messages[:len(adapter.calls[1].messages)] == adapter.calls[1].messages
        return result_step("The source was read.")

    adapter = ScriptedModelAdapter([tool_step(("dialogue.search_facts", {"query": "orchard key"})), follow, answer])
    model = RecordingModel(adapter, cap, ("SECRET_GRADE",))
    folder = tmp_path / "runtime"
    folder.mkdir()
    result = await _replay_case(case, model, folder.resolve(), "formal", lambda *unused: None, index_history=indexed)
    turn, = result["turns"]
    assert turn["verified"], turn.get("error") or turn.get("task", {}).get("error")
    assert turn["task"]["usage"]["model_calls"] == len(model.calls) == 2 + int(accept)
    assert turn["task"]["usage"]["tool_calls"] == 1 + int(accept)
    assert all(ctx.goal == adapter.calls[0].goal and question in ctx.goal for ctx in adapter.calls)
    if indexed:
        evidence = turn["fact_directory"]
        assert evidence["readable"] == 1 and evidence["reads"] == int(accept)
        assert evidence["reminders"] == int(hinted)
        assert all(type(v) is int for v in evidence.values())
    else:
        assert "fact_directory" not in turn
    for ctx, window in zip(adapter.calls, adapter.max_tokens_seen, strict=True):
        without = [m for m in ctx.messages if m.get("kind") != "memory_read_reminder"]
        added = context_sizes.measure(ctx.messages).est_tokens - context_sizes.measure(without).est_tokens
        assert window + added <= adapter.max_output_tokens
