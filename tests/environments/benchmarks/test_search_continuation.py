"""Synthetic paginated read tests. No dependency on scenario names, text, or judge data."""
import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest
from environments.benchmarks.harness_product import gaia2_native_product as product
from harness.action_planner import Action, CollectionRef, Observation, Step


def source(offset=0, end=6, *, identifier="s1", **changes):
    args = {"offset": offset, "hall": "south"}
    action = Action("museum.inventory", args)
    window = {"range": [0, end], "total": 42, "next_offset": end}
    window.update(changes)
    data = {"result_id": identifier, "source_window": window}
    ref = CollectionRef(identifier, "digest", action.name, args)
    return Step(action, Observation("", collection=ref, data=data))


def test_adjacent_scope_and_parameter_fidelity():
    step = source()
    action, total = product._scan_cursor([step], "s1")
    assert total == 42 and action == Action("museum.inventory", {"offset": 6, "hall": "south"})
    assert product._scan_next([step,source(6,12,identifier="s2")],action,total).arguments["offset"] == 12
    assert product._scan_next([step,source(6,12,total=44)],action,total) is None
    assert product._scan_next([step,source(6,6)],action,total) is None
    assert product._scan_cursor([step,source(6,12,identifier="s2")], "s1") is None
    assert product._scan_cursor([step], "missing") is None


@pytest.mark.parametrize("change", [
    {"next_offset":None}, {"range":[1,6]}, {"total":True}, {"total":6},
    {"range":[0,True]}, {"next_offset":5}, {"next_offset":7}, {"next_offset":True},
])
def test_no_continuation_without_a_live_gap_free_prefix(change):
    assert product._scan_cursor([source(**change)],"s1") is None


@pytest.mark.parametrize("barrier", [
    Step(Action("museum.rename",{}),Observation("",verified_write=True)),
    Step(Action("wait",{}),Observation("")),
    Step(Action("describe",{}),Observation("",blocked="request_changed")),
    Step(Action("finish",{}),Observation("")),
])
def test_scope_change_invalidates_batch(barrier):
    assert product._scan_cursor([source(),barrier],"s1") is None


def test_no_synthetic_observation_or_action_injection():
    obs = source().observation
    candidate = Step(Action("museum.erase", {}), obs)
    assert product._scan_cursor([candidate], "s1") is None
    assert product._scan_cursor([Step(source().action, Observation("",data=obs.data))], "s1") is None
    assert product._scan_cursor([Step(Action("read_result",{}),obs)], "s1") is None
    for value in ('{"summary":"missing archives"}','{"answer":"no idea"}'):
        with pytest.raises(ValueError):
            product._worker_action(value, [])
    for example in product._CLOSING.split(" or "):
        act, repaired = product._worker_action(example, [])
        assert act.name in {"finish","stop"} and not repaired


@pytest.mark.parametrize("terminal,status", [
    ('{"name":"finish","arguments":{"answer":"six"}}',"submitted"),
    ('{"name":"stop","arguments":{"summary":"insufficient observations"}}',"incomplete"),
    ('{"answer":"six"}',"incomplete"),
])
def test_step_budget_reserves_two_turns_without_relabeling(monkeypatch,tmp_path,terminal,status):
    model = SimpleNamespace(cap=6,calls=[])
    replies = iter([
        '{"name":"museum.inventory","arguments":{"hall":"south","offset":0}}',
        '{"name":"continue_source","arguments":{"result_id":"s1","pages":12}}',
        '{"summary":"missing records"}',terminal,
    ])
    prompts, operations = [], []

    @asynccontextmanager
    async def provider(*args):
        yield model

    @asynccontextmanager
    async def session(*args):
        yield None, None, ()

    async def spawn(*args,**kwargs):
        return SimpleNamespace(stdin=SimpleNamespace(close=lambda: None),returncode=0)

    async def receive(*args):
        return {"goal":"Count exhibits for a gallery.", "apps":["museum"]}

    async def send(_,action,**kwargs):
        operations.append(action)
        if action.name == "finish":
            return {"final":{"tool_counts":{"AgentUserInterface.send_message_to_user":1},
                             "native_daemon_status":"complete"}}
        assert action.name == "museum.inventory"
        n = len(operations)
        if n > 1:
            assert kwargs["fence"] is True
        obs=source(6*(n-1),6*n,identifier="s"+str(n)).observation
        return dict(observation=json.dumps(obs.data),truncated=False,messages=[],blocked=None,
                    page=None,collection=vars(obs.collection),verified_write=False,read_verified=False)

    async def conversation(api):
        return "anonymous"

    async def turn(system,api,cid,prompt,key):
        prompts.append(prompt)
        model.calls.append(key)
        assert model.cap == (4 if len(prompts)<=2 else 6)
        return {"verified":True, "receipt":{"task_id":key}, "task":{"model_measurements":[]},
                "reply":{"status":"succeeded","text":next(replies)}}

    for name, value in {"native_launch":lambda *args:([],{}), "_receive":receive, "_send":send,
                        "formal_model":provider,"product_session":session, "new_conversation":conversation,
                        "product_turn":turn}.items():
        monkeypatch.setattr(product,name,value)
    monkeypatch.setattr(product.asyncio,"create_subprocess_exec",spawn)
    out=tmp_path/"trial"
    asyncio.run(product.solve(tmp_path,out,"search","fixture",None,None,"/python",6))
    report=json.loads((out/"run.json").read_bytes())
    assert len(report["steps"])==6 and len(prompts)==report["model_calls"]==4
    assert all("Closing turn." in p and product._CLOSING in p for p in prompts[-2:])
    assert [a.arguments["offset"] for a in operations if a.name=="museum.inventory"]==[0,6,12,18]
    assert report["status"]==status
    if status=="submitted":
        assert operations[-1].arguments=={"answer":"six"} and not report["steps"][-1]["answer_rewritten"]
    else:
        assert len(operations)==4
        if terminal.startswith('{"answer"'):
            assert report["stop_reason"]=="invalid_closing_action"
