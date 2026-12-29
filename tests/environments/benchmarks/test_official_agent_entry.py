"""Dry checks for the native plugin boundaries, without external API calls."""
from contextlib import asynccontextmanager
from io import StringIO
import json
import sys
from types import SimpleNamespace

import pytest
from harness.runtime.models import ScriptedModelAdapter, tool_step
from environments.benchmarks.harness_product import personal_common, sheet_worker
from environments.benchmarks.harness_product.longmem_official import installed
from environments.benchmarks.harness_product.product import RecordingModel


def test_register_only_for_upstream_evaluation():
    argv = sys.argv
    original = lambda *args: None
    api = SimpleNamespace(METHODS={"no_retrieval"}, build_memory_config=original)
    registry = {}

    def register(cls):
        registry[cls.memory_type] = cls
        return cls

    memory = SimpleNamespace(MEMORY_TYPES=registry, register_memory=register, Memory=object)
    with pytest.raises(RuntimeError, match="reader error"):
        with installed(api, memory, ["--domain", "web"]):
            assert sys.argv[1:] == ["--method", "dara_archive", "--domain", "web"]
            config = api.build_memory_config(SimpleNamespace(method="dara_archive"), None)
            assert config["memory_type"] in registry
            raise RuntimeError("reader error")
    assert api.METHODS == {"no_retrieval"} and not registry
    assert api.build_memory_config is original and sys.argv is argv


@pytest.mark.asyncio
async def test_worker_requests_native_tools_without_executing_on_host(monkeypatch, tmp_path):
    mark = tmp_path / "must-not-exist"
    script = ScriptedModelAdapter([
        tool_step(("view_xlsx", {"argv": ["input.xlsx", "list"]})),
        tool_step(("bash", {"command": f"touch {mark}"})),
        tool_step(("submit", {})),
    ])

    @asynccontextmanager
    async def offline(max_calls):
        yield RecordingModel(script, max_calls, ("PRIVATE-GOLD",))

    monkeypatch.setattr(personal_common, "formal_model", offline)
    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", "DEEPSEEK_KEY")
    monkeypatch.setenv("DEEPSEEK_KEY", "offline")
    output = StringIO()
    reader = [json.dumps(x) for x in ({"instruction": "Fill the workbook."},
                                     {"stdout": "Named Sheet", "exit_code": 0},
                                     {"stdout": "saved", "exit_code": 0})]
    await sheet_worker.run(reader, output, 3)
    replies = [json.loads(line) for line in output.getvalue().splitlines()]
    assert all(row["verified"] for row in replies)
    assert [r["decision"]["name"] for r in replies] == ["view_xlsx", "bash", "submit"]
    assert "Named Sheet" in script.calls[1].model_dump_json()
    assert not mark.exists()
