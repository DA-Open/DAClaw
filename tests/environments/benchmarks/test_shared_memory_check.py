"""Test the workbench card and independent persisted-evidence verifier."""
from copy import deepcopy
import json

import pytest

from environments.benchmarks.harness_product.memory_check import _exercise, check, exercise


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", [None, "显微样本"])
async def test_shared_memory_lifecycle_uses_fresh_conversations(tmp_path, topic):
    root = tmp_path / "isolated"
    root.mkdir()
    state = await (_exercise(root, topic) if topic else exercise(root))
    path = tmp_path / "result.json"
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert check(persisted)
    assert persisted["adapter_calls"] == 5
    assert persisted["tool_actions"] == 0
    assert "POST /memories/{memory_id}/forget" in persisted["product_routes"]

    without_memory_input = deepcopy(persisted)
    del without_memory_input["turns"]["revised"]["model_inputs"][:]
    assert not check(without_memory_input)

    with_old_answer = deepcopy(persisted)
    with_old_answer["turns"]["revised"]["timeline"][-1]["text"] = persisted["turns"]["recalled"]["timeline"][-1]["text"]
    assert not check(with_old_answer)

    without_retraction = deepcopy(persisted)
    del without_retraction["records"]["forgotten"]
    assert not check(without_retraction)
