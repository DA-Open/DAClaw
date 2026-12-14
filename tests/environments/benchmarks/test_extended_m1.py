"""R2 data separation and product clarification through authenticated API."""
from pathlib import Path

import pytest

from harness.runtime.models import ScriptedModelAdapter
from environments.benchmarks.harness_product.extended_m1 import (
    _CLARIFY, _notes_step, _trajectory_facts, _turn,
)


def test_trajectory_projection_excludes_answers_and_undisclosed_frames():
    row = {"id": "fixture-trace", "goal": "Open the example menu", "answer": "private grade label", "states": [
        {"step": 0, "url": "about:blank", "action": "open", "accessibility_tree": "Example setting",
         "thought": "hidden agent thought", "screenshot": "hidden-image.png", "answer": "hidden answer"},
    ]}
    projection, = _trajectory_facts(row)
    assert "Example setting" in projection and '"step": 0' in projection
    assert "hidden" not in projection and "private grade label" not in projection


@pytest.mark.asyncio
async def test_fresh_product_runs_distinguish_named_and_unnamed_notes():
    title = "Workout Plan - 2031-01-07"
    # The duration differs from the released case. The scripted adapter has
    # to use its current read receipt instead of a baked-in public answer.
    notes = [
        (title + "\nWorkout plan for 2031-01-07: 23 min cycling.", title),
        ("Workout Log - 2031-01-07\nWorkout log for 2031-01-07: 47 min cycling.",
         "Workout Log - 2031-01-07"),
        ("Workout Plan - 2031-01-08\nWorkout plan for 2031-01-08: 36 min cycling.",
         "Workout Plan - 2031-01-08"),
    ]

    named = ScriptedModelAdapter([_notes_step], repeat_last=True)
    reply = await _turn(f'Open the note titled "{title}", then read the duration.', notes, named)
    assert reply["verified"] and reply["reply"]["text"] == "23 minutes."
    assert reply["task"]["usage"]["tool_calls"] == 2
    assert "23 min cycling" not in str(named.calls[0].messages)
    assert "23 min cycling" in str(named.calls[-1].messages)

    unnamed = ScriptedModelAdapter([_notes_step], repeat_last=True)
    reply = await _turn("Open the note titled , then read the duration.", notes, unnamed)
    assert reply["verified"] and reply["reply"]["text"] == _CLARIFY
    assert reply["task"]["usage"]["tool_calls"] == 0
    assert "23 min cycling" not in str(unnamed.calls[0].messages)
