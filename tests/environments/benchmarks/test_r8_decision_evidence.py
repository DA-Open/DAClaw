"""Decision guidance and a post-turn evidence map use the ordinary HTTP Worker."""
from datetime import UTC, datetime
import json

import pytest

from environments.benchmarks.harness_product import personal_probes as probes
from environments.benchmarks.harness_product.personal_probes_inputs import Turn
from harness.personal.recommendations import choice_guidance
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


@pytest.mark.asyncio
async def test_choice_contract_is_current_turn_only_and_trace_does_not_change_read(tmp_path):
    turn = Turn("reply", "Which filter should we choose? Review several relevant saved records.", (
        ("Intake west", "Intake west needs a ceramic cartridge."),
        ("Intake east", "Intake east needs a steel mesh."),
    ), datetime(2027, 1, 1, tzinfo=UTC))
    observed = []
    for i, source in enumerate((turn, turn, probes._grounded_turn("personamem-v3", turn))):
        def search(ctx):
            guide = choice_guidance(turn.prompt)
            assert guide and guide not in source.prompt
            assert guide not in ctx.messages[0]["content"] and guide in ctx.messages[1]["content"]
            observed.append(([s.name for s in ctx.tool_specs], ctx.messages[1]["content"]))
            return tool_step(("dialogue.search_facts", {"query": "intake", "multiple": True}))

        def read(ctx):
            catalog = next(m["content"] for m in ctx.messages if m["role"] == "tool")
            rows = json.loads(catalog.splitlines()[1])
            west, = [r for r in rows if r["title"] == "Intake west"]
            return tool_step(("dialogue.read_fact", {"ref": west["ref"]}))

        def answer(ctx):
            assert any("ceramic cartridge" in m["content"] for m in ctx.messages if m["role"] == "tool")
            assert "fact_path" not in ctx.model_dump_json()
            return result_step("Use the ceramic cartridge on the west intake.")

        model = ScriptedModelAdapter([search, read, answer])
        result = await probes._turn(tmp_path, source, model, 3, trace_positions=i != 0)
        assert result["verified"] and len(result["task"]["model_measurements"]) == 3
        if not i:
            assert "fact_path" not in result
        else:
            trace = result["fact_path"]
            assert sorted(trace["catalogs"][0]) == [0, 1]
            assert trace["read_pages"] == [0] and trace["decision_use"] == "unknown"
            assert "memory:" not in json.dumps(trace)
            assert trace["read_spans"] == [[0, len(turn.facts[0][1])]]
            assert "ceramic" not in json.dumps(trace)
    assert observed[0] == observed[1]


def test_read_offsets_require_the_actual_excerpt_and_never_an_inferred_position():
    contents = "alpha repeat beta repeat"
    assert probes._read_span(contents, "repeat", 12) == [6, 12]
    assert probes._read_span(contents, "repeat", None) == [18, 24]
    assert probes._read_span(contents, "beta", 16) is None
    assert probes._read_span(contents, "unseen", None) is None
    assert probes._read_span(contents, "", None) is None
    assert probes._read_span("x" * 4000 + "later", "x" * 3, None) == [3997, 4000]


@pytest.mark.parametrize("goal", ["只告诉我事实，不要建议", "不要参考我的偏好，帮我选一份", "No advice; facts only.",
                                   "Which version did we use?", "What was the previous plan?"])
def test_no_choice_guidance_for_fact_only_or_memory_opt_out(goal):
    assert not choice_guidance(goal)


@pytest.mark.parametrize("goal", ["我想买台二手相机", "I'm considering switching labs.", "Shopping for a bike"])
def test_indirect_request_for_selection(goal):
    assert choice_guidance(goal)
