"""Daily actions that exercise the same bounded view and reconciliation as the evaluation adapters."""
import json

import pytest

from harness.api.scheduled_tasks import _pause_and_confirm
from harness.contracts import InvalidTransition
from harness.runtime.models import ScriptedModelAdapter
from harness.storage.scheduled_tasks import TaskSpec
from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio


async def test_ranking_queries_whole_authorized_source_and_checks_revision(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, peer, _):
        project = (await api.post("/projects", json={"name": "仓库"})).raise_for_status().json()["id"]
        uploaded = (await api.post(f"/foreground/projects/{project}/uploads",
                                    params={"filename": "stock.csv"}, content=b"part,stock\nA,2\nB,4\nC,1\nD,31\n",
                                    headers={"Idempotency-Key": "rank", "Content-Type": "application/octet-stream"}
                                    )).raise_for_status().json()
        url = f"/projects/{project}/sources/{uploaded['source_id']}/preview"
        body = {"column": 1, "descending": True, "expected_revision": uploaded["revision"]}
        assert (await peer.post(url, json=body)).status_code == 404
        assert (await api.post(url, json=body | {"expected_revision": uploaded["revision"] + 1})).status_code == 409
        assert (await api.post(url, json=body | {"column": -1})).status_code in (400, 422)
        receipt = (await api.post(url, json=body)).raise_for_status().json()
        report = await system.worker().run_once()
        assert report.task_id == receipt["task_id"]
        task = (await api.get(f"/tasks/{report.task_id}")).raise_for_status().json()
        preview = json.loads((await api.get("/artifacts/" + task["result_ref"])).raise_for_status().content)
        assert preview["rows"] == [["D", "31"], ["B", "4"], ["A", "2"]]


@pytest.mark.parametrize("outcome", ["tick", "lost", "renamed"])
async def test_pause_rechecks_scheduler_changes_and_never_replays_unknown_write(outcome):
    rule = dict.fromkeys(TaskSpec.model_fields)
    rule.update(id="daily", status="enabled", name="周报", last_status=None)
    expected = rule.copy()
    calls = []

    class Store:
        async def get(self, owner, identifier):
            assert owner == ACTOR and identifier == "daily"
            return rule.copy()

        async def edit(self, owner, identifier, spec, paused, now, *, expected):
            assert owner == ACTOR and paused and identifier == "daily" and rule == expected
            calls.append(identifier)
            if len(calls) == 1 and outcome != "lost":
                rule["last_status"] = "changed"
                if outcome == "renamed":
                    rule["name"] = "并发编辑"
                raise InvalidTransition("version changed")
            rule["status"] = "paused"
            if outcome == "lost":
                raise TimeoutError

    if outcome == "renamed":
        with pytest.raises(InvalidTransition):
            await _pause_and_confirm(Store(), ACTOR, expected, None, lambda: None)
        assert rule["status"] == "enabled" and len(calls) == 1
    else:
        receipt = await _pause_and_confirm(Store(), ACTOR, expected, None, lambda: None)
        assert receipt["status"] == "paused" and len(calls) == (2 if outcome == "tick" else 1)
