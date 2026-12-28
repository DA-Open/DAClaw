"""Real Worker with a scripted preference for one more inspection before submitting."""

import pytest

from harness.contracts import Limits, RunLane, TaskStatus, canonical_json
from harness.runtime.models import ModelConfig, OpenAIResponsesAdapter, ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_analysis_delivery import draft
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system, outlet, rendered_ref

TOTAL = "SELECT 'all' AS period, sum(qty) AS units FROM crates"
PREVIEW = "SELECT * FROM crates LIMIT 1"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "single", "batch", "grouped", "chart", "report", "readback", "weak", "empty", "short", "ignore", "ready",
    "exact", "batch_exact",
])
async def test_analysis_last_inspection(tmp_path, case):
    source = tmp_path / "crates.csv"
    source.write_text("site,qty\nA,7\nA,5\nB,4\n", encoding="utf-8")
    extras = {"batch": ["chart", "report"], "batch_exact": ["chart", "report"], "short": ["chart", "report"],
              "chart": ["chart"], "report": ["report"]}.get(case, [])
    goal = "Total the crate quantities."
    if case in {"grouped", "exact"}:
        goal += " Then report the units."
    if case == "empty":
        goal = "Total crates at site C."
    goal += "".join(f" Include a {name}." for name in extras)
    long = case in {"single", "batch"}
    queries = [TOTAL]
    if long:
        queries = [PREVIEW, "SELECT floor_count FROM crates", TOTAL,
                   "SELECT site, sum(qty) FROM crates GROUP BY site ORDER BY site",
                   "SELECT min(qty) FROM crates", "SELECT max(qty) FROM crates",
                   "SELECT count(*) FROM crates", "SELECT count(distinct site) FROM crates",
                   "SELECT avg(qty) FROM crates"]
    if case == "weak":
        queries = [PREVIEW, PREVIEW.replace("1", "2")]
    if case == "empty":
        queries = [TOTAL.replace("sum(qty)", "qty") + " WHERE site = 'C'"]
    already_written = case in {"report", "chart", "ready"}
    spare = 2 if case in {"exact", "batch_exact"} else 0
    limits = Limits(max_model_calls=len(queries) + 3 + int(already_written or case in {"readback", "ignore"}) + spare,
                    max_tool_calls={"short": 3, "exact": 3, "batch_exact": 5}.get(case, 24))
    requests = OpenAIResponsesAdapter(ModelConfig(provider="openai", model="offline"), client=object())
    actions = []
    selected = []

    def decide(ctx):
        step = len(actions)
        request = requests.build_request(ctx)
        tools = [tool["name"] for tool in request["tools"]]
        choice = request.get("tool_choice", {}).get("name")
        plan = next((m["content"] for m in reversed(ctx.messages) if m.get("kind") == "analysis_plan"), "")
        if step:
            previous = model.calls[-2]
            assert ctx.messages[:len(previous.messages)] == previous.messages
        if ctx.remaining_budget.model_calls == 1 or not ctx.remaining_budget.tool_calls:
            assert tools == ["submit_result"]
        else:
            assert {"artifacts_read", "data_query", "artifacts_write", "submit_result"} <= set(tools)
        refs = query_refs(ctx)
        if not step:
            reply = tool_step(("data.connect", {"path": str(source), "name": "crates"}))
        elif step <= len(queries):
            assert not choice
            reply = tool_step(("data.query", {"sql": queries[step - 1]}))
        elif case in {"readback", "ignore"} and step == 2:
            assert not choice
            reply = tool_step(("artifacts.read", {"artifact_id": refs[0]}))
        elif len(tools) == 1 or (case == "ready" and selected):
            assert not choice
            artifacts = {}
            if any("wrote artifact 'analysis'" in t for t in tool_texts(ctx)):
                artifacts["analysis"] = written_artifact(ctx)
            for key in extras:
                if any(f"{key}_ref: " in t for t in tool_texts(ctx)):
                    artifacts[key] = rendered_ref(ctx, key)
            reply = result_step("Results attached.", artifacts, selected)
        else:
            if long:
                assert len(refs) == 8 and "status: failed" in tool_texts(ctx)[2]
            ref = refs[1 if long else 0]  # cite the aggregate, never the later diagnostic
            write = draft("Total {{total}} units.", ref, number_refs=[outlet("total", ref, "units", 0, "all")])
            chart = ("charts.render", {"title": "Crates", "query_ref": ref})
            report = ("reports.render", {"title": "Crates", "sections": [{"type": "table", "query_ref": ref}]})
            if already_written and not selected:
                assert not choice
                selected.append(ref)
                reply = tool_step(write)
            elif case == "empty":
                assert not choice
                selected.append(ref)
                reply = tool_step(draft("No data at site C.", ref))
            elif case in {"batch", "batch_exact"} and all(t in plan for t in (write[0], chart[0], report[0])):
                assert not choice
                selected.append(ref)
                reply = tool_step(write, chart, report)
            elif choice and case != "ignore":
                call = {"artifacts_write": write, "charts_render": chart, "reports_render": report}[choice]
                if call == write:
                    selected.append(ref)
                reply = tool_step(call)
            else:
                reply = tool_step(("artifacts.read", {"artifact_id": ref}))
        actions.append([c.tool for c in reply.tool_calls] or ["submit_result"])
        print(case, step + 1, tools, choice, actions[-1], len(canonical_json(request).encode()),
              plan if ctx.remaining_budget.model_calls == 2 + spare else "")
        return reply

    model = ScriptedModelAdapter([decide], repeat_last=True)
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        response = await api.post("/tasks", headers={"Idempotency-Key": "inspection"}, json={
            "goal": goal, "capability_ref": "data_analysis@4", "prefer_background": True,
            "input_refs": [f"file:{source}"], "limits": limits.model_dump(mode="json"),
            "acceptance": {"required_artifacts": ["analysis", *extras], "checks": [
                {"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"},
            ]},
        })
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)
        print(case, task.status, task.usage, task.error)
        assert not task.usage.exceeded(limits) and task.limits == limits
        verdict, = await repos.verifications.list_for_task(task_id)
        if case in {"weak", "short", "ignore"}:
            assert task.status is TaskStatus.FAILED and verdict.status == "failed"
            penultimate = model.calls[-2]
            assert penultimate.tool_choice == ("artifacts.write" if case == "ignore" else None)
            if case == "short":
                notice = next(m for m in reversed(penultimate.messages) if m.get("kind") == "analysis_plan")
                assert "Too few tool calls" in notice["content"]
            return
        assert task.status is TaskStatus.SUCCEEDED and verdict.status == "passed"
        assert actions.count(["artifacts.read"]) == int(case == "readback")
        assert task.usage.model_calls == limits.max_model_calls - int(case == "ready") - spare
        if spare:
            assert task.usage.tool_calls == limits.max_tool_calls
        last = model.calls[-1]
        body = (await api.get(f"/artifacts/{written_artifact(last)}")).raise_for_status().text
        assert selected[0] in body
        assert ("No data at site C." if case == "empty" else "16<!-- da-ref:") in body
        for key in extras:
            assert (await api.get(f"/artifacts/{rendered_ref(last, key)}")).raise_for_status().content
