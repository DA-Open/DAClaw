"""The capacity driver must account for every replica of a scaled service."""
import json
from pathlib import Path

import pytest

from harness.capabilities import load_pack
from scripts.harness import w6_capacity


def test_capacity_sample_contains_all_replicas(w7_compose, monkeypatch):
    samples = w6_capacity.Samples(w7_compose)
    requested = []

    def stats(*args):
        requested.extend(args[5:])
        samples.stop.set()
        return "\n".join(json.dumps({
            "ID": container[:12], "MemUsage": f"{index}MiB / 288MiB",
            "CPUPerc": f"{index}.15%", "PIDs": str(index),
        }) for index, container in enumerate(w7_compose.ids, 1))

    monkeypatch.setattr(w6_capacity, "shell", stats)
    monkeypatch.setattr(w6_capacity, "meminfo", lambda: (8 * 2**30, 6 * 2**30))
    monkeypatch.setattr(w6_capacity, "guest_cpu_ticks", lambda: {"total": 200, "idle": 190})
    samples.collect()

    assert requested == w7_compose.ids
    assert samples.errors == []
    observed = samples.records[0]["containers"]
    assert [replica["id"] for replica in observed] == w7_compose.ids
    assert [replica["cpu_percent"] for replica in observed] == [1.15, 2.15, 3.15]
    assert [replica["memory_bytes"] for replica in observed] == [2**20, 2 * 2**20, 3 * 2**20]
    assert samples.records[0]["pg"] == {"regular_max": 97, "used": 8}


def test_compose_inventory_matches_full_docker_inspect_ids(tmp_path, monkeypatch):
    compose = w6_capacity.Compose(tmp_path, "test-capacity")
    full = "a" * 64

    def listing(*args):
        id_ = full if "--no-trunc" in args else full[:12]
        return json.dumps({"ID": id_, "Service": "foreground"})

    monkeypatch.setattr(compose, "run", listing)
    assert compose.replicas() == {full: "foreground"}


@pytest.mark.parametrize(("pack_name", "goal", "observations", "actions", "artifact"), [
    ("data_analysis_v4.yaml", "Review sales totals for the synthetic dataset", [
        "status: succeeded",
        "status: succeeded\nquery_ref: query:capacity-fixture",
        "wrote artifact 'analysis' as artifact:capacity-analysis",
    ], ["data_connect", "data_query", "artifacts_write", "submit_result"], "analysis"),
    ("data_card.yaml", "Profile the synthetic dataset", [
        'status: succeeded\n{"action_id": "act_capacity", "profile": {}}',
        "wrote artifact 'data_card' as artifact:capacity-profile",
    ], ["data_profile", "artifacts_write", "submit_result"], "data_card"),
])
def test_capacity_model_follows_the_fixture_goal_with_shared_tools(pack_name, goal, observations, actions, artifact):
    pack = load_pack(Path("src/harness/capabilities") / pack_name)
    assert pack.result_artifact == artifact
    # W7 also exposed data.profile to @4. It is already in the data card pack.
    allowed_tools = pack.tools | {"data.profile"}
    assert {"data.profile", "data.query"} <= allowed_tools
    path = "/data/capacity-1/sales.csv"
    request = {
        "messages": [{"role": "user", "content": f"## Goal\n{goal} {path}"}],
        "tools": [{"function": {"name": name.replace(".", "_")}} for name in sorted(allowed_tools)],
    }
    for index, action in enumerate(actions):
        name, arguments = w6_capacity.next_capacity_step(request)
        assert name == action
        if name == "artifacts_write":
            assert arguments["name"] == artifact
        if name == "submit_result":
            assert artifact in arguments["artifacts"]
        if index < len(observations):
            request["messages"].append({"role": "tool", "content": observations[index]})


@pytest.fixture
def w7_compose():
    class ScaledProject:
        ids = [symbol * 64 for symbol in ("a", "b", "c")]

        def replicas(self):
            return dict(zip(self.ids, ("foreground", "foreground", "background")))

        def psql(self, query):
            return "97|8"

    return ScaledProject()
