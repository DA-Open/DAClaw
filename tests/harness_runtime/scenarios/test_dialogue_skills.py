"""The API, history and execution path agree on optional skills."""
import pytest

from harness.contracts import NotFound, RunLane
from harness.runtime.models import ScriptedModelAdapter
from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients, page, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup
from .test_w7_data_transform import upload

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("output", [None, "markdown"])
async def test_turn_skill_selection_is_persistent_and_enforced(repos, tmp_path, output):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    path = tmp_path / "units.csv"
    path.touch()
    async with system.lifespan(), clients(system) as (api, peer, _):
        catalog = await response_json(api.get("/dialogue/skills"))
        assert {r["id"] for r in catalog["items"] if r["enabled"]} >= {"table_analysis", "charts"}
        project = (await response_json(api.post("/projects", json={"name": "units"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        await upload(api, path, "v1", b"units\n5\n")
        source = await response_json(api.post(f"/projects/{project}/sources", json={"path": str(path)}))
        args = {"mode": "analysis", "source_ids": [source["id"]]}
        opts = {"skills": []} if output is None else {"analysis_output": output}
        item = await response_json(send(api, cid, "Count units", "test", **opts, **args))
        assert (await response_json(send(api, cid, "Count units", "test", **opts, **args))) == item
        invalid = dict(analysis_output="markdown", skills=["charts"])
        assert (await send(api, cid, "Chart", "mixed", **invalid, **args)).status_code == 400
        assert (await send(api, cid, "Hi", "chat", mode="text", analysis_output="markdown")).status_code == 400
        assert (await send(api, cid, "Count units", "test", **args)).status_code == 409
        assert (await send(api, cid, "Count units", "bad-mode", skills=["data_transform"], **args)).status_code == 400
        assert (await send(api, cid, "Count units", "bad-tool", skills=["external_cmd"], **args)).status_code == 400
        assert (await peer.get(f"/conversations/{cid}/messages")).status_code == 404
        lease = await system.tasks.claim("skills", [RunLane.FOREGROUND])
        task = await system.tasks.get(ACTOR.scope_id, item["task_id"])
        profile = system.agents.resolve_ref(task.agent_profile_ref)
        ctx = await system.builder.build(task, profile, lease)
        shown = {tool.name for tool in ctx.tool_specs}
        assert "data.query" in shown and "charts.render" not in shown
        with pytest.raises(NotFound):
            await system.dialogue.tool_source(task, "charts.render")
        assert ("reports.render" in shown) == (output is None)
        if output is not None:
            with pytest.raises(NotFound):
                await system.dialogue.tool_source(task, "reports.render")
        assert (await page(api, cid))["items"][0]["skills"] == ([] if output is None else ["table_analysis"])
        for key, chart_options in [("legacy", {}), ("enabled", {"skills": ["charts", "table_analysis"]})]:
            next_item = await response_json(send(api, cid, "Plot units", key, **args, **chart_options))
            next_task = await system.tasks.get(ACTOR.scope_id, next_item["task_id"])
            assert await system.dialogue.tool_source(next_task, "charts.render") is None
            assert await system.dialogue.tool_source(next_task, "reports.render") is None
        system.policy.disabled_tools = frozenset({"data.connect"})
        restricted = await response_json(api.get("/dialogue/skills"))
        assert not any(i["enabled"] for i in restricted["items"] if i["mode"] == "analysis")
        assert (await send(api, cid, "Count units", "no-base", skills=[], **args)).status_code == 400
        assert await response_json(send(api, cid, "Count units", "test", **opts, **args)) == item
