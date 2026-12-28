"""Offline checks for the native action and grading boundaries. No provider or Docker call."""
import json

import pytest

from environments.benchmarks.harness_product import official_dataclaw_worker as worker
from environments.benchmarks.harness_product.official_dataclaw_relay import check_native_worker


def request():
    return {
        "model": worker.ds.MODEL,
        "max_completion_tokens": 16384,
        "stream": True,
        "tools": [{"function": {"name": name, "parameters": {"type": "object"}}} for name in worker.TOOLS],
        "messages": [
            {"role": "system", "content": "OpenClaw"},
            {"role": "user", "content": [{"type": "text", "text": "public request"}]},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "normalized", "function": {"name": "exec", "arguments": '{"command":"pwd"}'},
            }]},
            {"role": "tool", "tool_call_id": "normalized", "content": "/tmp_workspace"},
        ],
    }


def test_bound_tool_id_and_complete_observation():
    prior = [([{"id": "provider", "name": "exec", "args": {"command": "pwd"}}], {"protocol": "local"})]
    raw = request()
    messages, specs = worker.native_view(json.dumps(raw), "public request", prior)
    assert messages[-2]["tool_calls"][0]["id"] == messages[-1]["tool_call_id"] == "provider"
    assert messages[-2]["native"] == {"protocol": "local"}
    assert messages[-1]["content"] == "/tmp_workspace"
    assert [s.name for s in specs] == list(worker.TOOLS)
    raw["messages"][2]["tool_calls"][0]["function"]["arguments"] = '{"command":"whoami"}'
    with pytest.raises(ValueError, match="differs"):
        worker.native_view(json.dumps(raw), "public request", prior)


@pytest.mark.parametrize("tamper", ["tool", "task", "source", "limit"])
def test_protect_native_view(tamper):
    raw = request()
    if tamper == "tool":
        raw["tools"].append({"function": {"name": "extra"}})
    elif tamper == "task":
        raw["messages"][1]["content"][0]["text"] = "unrelated"
    elif tamper == "limit":
        raw["max_completion_tokens"] += 1
    with pytest.raises(ValueError):
        worker.native_view(json.dumps(raw), "public request", [])


def test_reject_replay_and_unfinished_transcript():
    turn = dict(model=worker.ds.MODEL, attempts=1, verified=True, errors=[], actions=[])
    result = dict(complete_trace=True, answer="final", usage={"request_count": 1})
    info = dict(live=True, turns=[turn], calls=[dict(blocked_fixture_label=False)],
                items={"task": result}, max_output_tokens=16384)
    check_native_worker(info, "task", live=True)
    for field in (dict(actions=["exec"]), dict(verified=False), dict(model="scripted"), dict(attempts=2)):
        with pytest.raises(ValueError, match="Incomplete"):
            check_native_worker(info | {"turns": [turn | field]}, "task", live=True)
    with pytest.raises(ValueError, match="Incomplete"):
        check_native_worker(info | {"live": False}, "task", live=True)


@pytest.mark.parametrize("prior,sample", [(None, "unregistered"), ("old", worker.CASES[1]), (None, None)])
def test_recovery_and_independent_native_sampling_are_disjoint(tmp_path, prior, sample):
    with pytest.raises(ValueError, match="known sample"):
        worker.stage(tmp_path, prior, tmp_path / "check", False, sample=sample)
    assert not (tmp_path / "check").exists()


@pytest.mark.parametrize("text,empty", [("", True), ("== no data\n--- section", True), ("0", False),
                                       ("== rows\n0.00", False), ("== total 12", False),
                                       ("item,quantity\nA,0", False)])
def test_empty_exec_does_not_discard_a_real_zero_or_label_other_tools(text, empty):
    result = {"role": "tool", "name": "exec", "content": text}
    assert worker.inconclusive_exec(result) is empty
    assert not worker.inconclusive_exec(result | {"name": "read"})


@pytest.mark.asyncio
async def test_inconclusive_exec_reminds_worker_but_retains_output_and_decision(tmp_path):
    raw = request()
    raw["messages"][-1]["content"] = "== inventory\n== balance"
    echoes = [([{"id": "provider", "name": "exec", "args": {"command": "pwd"}}], None)]
    inner = worker.product.ScriptedModelAdapter([worker.result_step("unresolved")], max_output_tokens=worker.OUTPUT)
    adapter = worker.product.RecordingModel(inner, worker.CAP, worker.PRIVATE)
    model = worker.NativeWorkerModel(inner.model, lambda role: None)
    model.max_output_tokens = worker.OUTPUT
    row = {}
    runtime = tmp_path / "session"
    runtime.mkdir()
    async with worker.product_session(runtime.resolve(), model, limits=worker.LIMITS) as (system, api, _):
        decision = await worker.turn(system, api, model, adapter, json.dumps(raw).encode(), "public request", echoes, row)
    assert row["verified"] and row["inconclusive_exec"] and decision == {"text": "unresolved"}
    assert inner.calls[0].messages[-1]["content"] == raw["messages"][-1]["content"]
    assert any("only headings" in msg["content"] for msg in inner.calls[0].messages if msg["role"] == "system")
    assert len(inner.calls) == 1


@pytest.mark.parametrize("prefix", ["", "[Tue 2025-04-01 19:05 UTC] "])
def test_native_request_unchanged(prefix):
    packet = request()
    task = " \n项目说明\r\nA and B\n "
    packet["messages"] = packet["messages"][:2]
    packet["messages"][1]["content"][0]["text"] = prefix + task
    rows, _ = worker.native_view(json.dumps(packet), task, [])
    assert rows[1]["content"] == prefix + task


@pytest.mark.parametrize("text", [
    "public request\nextra",
    "prefix public request",
    "public requestpublic request",
    "[Tue 2025-04-01 19:05 UTC] public request ",
    "[Tue 2025-04-01 19:05 UTC]  public request",
    "[Tue 2025-04-01 19:05 UTC] extra public request",
])
def test_native_request_rejects_additions(text):
    packet = request()
    packet["messages"] = packet["messages"][:2]
    packet["messages"][1]["content"] = text
    with pytest.raises(ValueError, match="OpenClaw task"):
        worker.native_view(json.dumps(packet), "public request", [])


def test_interpreter_is_local_to_wsl_and_passed_as_one_argument(monkeypatch):
    monkeypatch.setattr(worker, "wsl", lambda path: "/mnt/d/fixtures")
    monkeypatch.delenv("DARA_DATACLAW_WSL_PYTHON", raising=False)
    assert "/usr/bin/python3.13" in worker.command(None, None, None)
    monkeypatch.setenv("DARA_DATACLAW_WSL_PYTHON", "/opt/local tools/python3")
    assert "/opt/local tools/python3" in worker.command(None, None, None)
    monkeypatch.setenv("DARA_DATACLAW_WSL_PYTHON", "python3")
    with pytest.raises(ValueError, match="absolute path"):
        worker.command(None, None, None)
