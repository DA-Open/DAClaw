"""The capacity driver must account for every replica of a scaled service."""
import json

import pytest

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


@pytest.fixture
def w7_compose():
    class ScaledProject:
        ids = [symbol * 64 for symbol in ("a", "b", "c")]

        def replicas(self):
            return dict(zip(self.ids, ("foreground", "foreground", "background")))

        def psql(self, query):
            return "97|8"

    return ScaledProject()
