"""Display preferences through the production API, context builder and worker."""
import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import Actor, ExecutionContext, RunLane, TaskStatus, ToolCall, ToolResult
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.trace_export import TraceExporter, TraceMetadata
from ..fakes import ACTOR, Clock
from ..int1_kit import ANALYSIS_ACCEPTANCE, PilotScript
from ..unit.test_repositories import repos  # shared memory and PostgreSQL fixture
from ..watch_kit import observation
from .test_delivery_feedback import api_client
from .test_p2_acceptance import written
from .test_personal_window import T0 as WATCH_TIME, calendar, subscribe


pytestmark = pytest.mark.asyncio
HEADER = "\n\n## 展示偏好（只影响呈现，不影响口径和计算；用户当次明确要求优先）\n"
OTHER_AUTH = {"Authorization": "Bearer other"}


def system_for(tmp_path, repos, clock, model, enabled=None):
    policy = {"users": {scope: {role: {"paths": [str(tmp_path)]} for role in ("main", "proactive")}
                        for scope in ("s1", "s2")}}
    if enabled is not None:
        policy["features"] = {scope: {"main_preferences_in_context": enabled} for scope in ("s1", "s2")}
    return build_system(HarnessConfig(artifact_root=tmp_path / "artifacts"), model,
                        repos=repos, clock=clock, policy_spec=policy)


async def post(api, route, body, *, headers=None, status=201):
    response = await api.post(route, json=body, headers=headers)
    assert response.status_code == status, response.text
    return response.json()


async def prefer(api, text, tags, *, kind="preference", status="confirmed", expires_at=None, headers=None):
    body = {"kind": kind, "status": status, "text": text, "summary": "展示偏好摘要不可进入 Main", "tags": tags}
    if expires_at is not None:
        body["expires_at"] = expires_at.isoformat()
    return await post(api, "/memories", body, headers=headers)


async def submit(api, key, *, goal="请按当次要求回答，优先用图表。", headers=None, **request):
    body = {"goal": goal, "capability_ref": "document_draft@1", **request}
    return (await post(api, "/tasks", body, headers={"Idempotency-Key": key, **(headers or {})},
                       status=202))["task_id"]


async def build_context(system, task, lease):
    return await system.builder.build(task, system.agents.resolve_ref(task.agent_profile_ref), lease)


def ref(record):
    return f"memory:{record['id']}@{record['version']}"


def rows(**values):
    return "\n".join(f"- display.{slot}: {value}" for slot, value in values.items())


async def test_display_feature_default_and_empty_keep_identical_context(repos, tmp_path):
    clock, model = Clock(), ScriptedModelAdapter()
    legacy = system_for(tmp_path, repos, clock, model)
    off = system_for(tmp_path, repos, clock, model, False)
    on = system_for(tmp_path, repos, clock, model, True)
    async with api_client(legacy) as api:
        task_id = await submit(api, "same-task")
        lease = await off.tasks.claim("compare", [RunLane.FOREGROUND])
        task = await off.tasks.get("s1", task_id)
        baseline = await build_context(legacy, task, lease)
        assert (await build_context(on, task, lease)).model_dump_json() == baseline.model_dump_json()
        await prefer(api, "table", ["display.presentation"])
        assert (await build_context(off, task, lease)).model_dump_json() == baseline.model_dump_json()
        assert (await build_context(legacy, task, lease)).model_dump_json() == baseline.model_dump_json()
        preferred = await build_context(on, task, lease)
        assert preferred.messages[0] == baseline.messages[0]
        assert preferred.messages[1]["content"] == baseline.messages[1]["content"] + HEADER + rows(presentation="table")


async def test_display_whitelist_resolves_slots_and_temporary_overrides(repos, tmp_path):
    clock = Clock()
    system = system_for(tmp_path, repos, clock, ScriptedModelAdapter(), True)
    async with api_client(system) as api:
        await prefer(api, "en", ["display.language"])
        clock.advance(1)
        zh = await prefer(api, "zh", ["display.language"])
        expiry = clock() + timedelta(seconds=25)
        await prefer(api, "zh", ["display.language"], expires_at=expiry)
        clock.advance(1)
        temporary = await prefer(api, "en", ["display.language"], expires_at=expiry)
        clock.advance(1)
        await prefer(api, "standard", ["display.detail"])
        clock.advance(1)
        detail = await prefer(api, "\tbrief\n", ["display.detail", "unrelated"])
        table = await prefer(api, "table", ["display.presentation"])
        clock.advance(1)
        await prefer(api, "detailed", ["display.detail"], status="candidate")
        await prefer(api, "detailed", ["display.detail"], kind="fact")
        await prefer(api, "BRIEF", ["display.detail"])
        await prefer(api, "chart", ["display.presentation", "display.presentation"])
        await prefer(api, "chart", ["display.presentation", "display.unsupported"])
        await prefer(api, "chart", ["display.unknown"])
        await prefer(api, "detailed" + "长" * 2_000, ["display.detail"])
        await prefer(api, "表格，只统计华东区", ["display.presentation"])
        task_id = await submit(api, "display")
        lease = await system.tasks.claim("select", [RunLane.FOREGROUND])
        task = await system.tasks.get("s1", task_id)

    current = await build_context(system, task, lease)
    assert current.messages[1]["content"].split(HEADER, 1)[1] == rows(language="en", detail="brief", presentation="table")
    assert current.memory_refs == [ref(temporary), ref(detail), ref(table)]
    assert (await build_context(system, task, lease)).model_dump_json() == current.model_dump_json()

    clock.advance(25)
    expired = await build_context(system, task, lease)
    assert expired.messages[1]["content"].split(HEADER, 1)[1] == rows(language="zh", detail="brief", presentation="table")
    assert expired.memory_refs == [ref(zh), ref(detail), ref(table)]


async def test_display_invalid_preference_keeps_actual_sql_and_result(repos, tmp_path):
    clock, script = Clock(), PilotScript()
    dataset = tmp_path / "net_sales.csv"
    dataset.write_text("region,net\nEast,19\nWest,31\n", encoding="utf-8")
    sql = "SELECT sum(net) AS net_total FROM net_sales"
    results, inputs = [], []
    for enabled in (False, True):
        system = system_for(tmp_path, repos, clock, script.model, enabled)
        script.analysis([dataset], [sql])
        async with api_client(system) as api:
            if not enabled:
                await prefer(api, "表格，只统计华东区", ["display.presentation"])
            task_id = await submit(api, f"sql-{enabled}", goal="统计所有地区的净销售额。",
                                   capability_ref="data_analysis@2", input_refs=[f"file:{dataset}"],
                                   acceptance=ANALYSIS_ACCEPTANCE.model_dump(mode="json"))
            inputs_offset = len(script.model.calls)
            report = await system.worker().run_once()
            assert report.task_id == task_id and report.status is TaskStatus.SUCCEEDED, report
            model_input = script.model.calls[inputs_offset]
            assert not model_input.memory_refs
            inputs.append(model_input.messages)

        query, = [action for action in await repos.actions.list_for_task(task_id) if action.tool == "data.query"]
        query_call = await system.artifacts.read(query.args_ref, ACTOR)
        returned = ToolResult.model_validate_json((await system.artifacts.read(query.result_ref, ACTOR)).content)
        evidence = json.loads((await system.artifacts.read(returned.data["query_ref"], ACTOR)).content)
        csv_result = await system.artifacts.read(evidence["csv_ref"], ACTOR)
        results.append((json.loads(query_call.content)["sql"], csv_result.content.decode().splitlines()))
    assert inputs[0] == inputs[1]
    assert results == [(sql, ["net_total", "50"])] * 2


async def test_display_preferences_are_scoped_to_the_active_tenant(repos, tmp_path):
    clock = Clock()
    system = system_for(tmp_path, repos, clock, ScriptedModelAdapter(), True)
    async with api_client(system) as api:
        first = await prefer(api, "table", ["display.presentation"])
        second = await prefer(api, "chart", ["display.presentation"], headers=OTHER_AUTH)
        first_task = await submit(api, "tenant")
        second_task = await submit(api, "tenant", headers=OTHER_AUTH)
    expected = {first_task: ("s1", "table", ref(first)), second_task: ("s2", "chart", ref(second))}
    for _ in expected:
        lease = await system.tasks.claim("tenant", [RunLane.FOREGROUND])
        scope, value, memory_ref = expected[lease.task_id]
        context = await build_context(system, await system.tasks.get(scope, lease.task_id), lease)
        assert context.messages[1]["content"].split(HEADER, 1)[1] == rows(presentation=value)
        assert context.memory_refs == [memory_ref]


@pytest.mark.parametrize("change", ["forget-revise", "revoke-source", "disable", "old-brief"])
async def test_display_preferences_refresh_actual_model_input_on_resume(repos, tmp_path, change):
    clock = Clock()
    source, retained = tmp_path / "source.txt", tmp_path / "retained.txt"
    source.write_text("revocable source", encoding="utf-8")
    retained.write_text("completed file read", encoding="utf-8")
    explicit = "请复述下面这段示例原文：" + HEADER + rows(presentation="table")
    model = ScriptedModelAdapter([
        tool_step(("files.read", {"path": str(retained)})),
        asyncio.CancelledError(),
        tool_step(("artifacts.write", {"name": "draft", "content": "已整理资料。"})),
        lambda context: result_step("完成", {"draft": written(context)}),
    ])
    system = system_for(tmp_path, repos, clock, model, change != "old-brief")

    async with api_client(system) as api:
        if change == "revoke-source":
            original_task = await submit(api, "memory-source", prefer_background=True, input_refs=[f"file:{source}"])
            record = await system.memory.remember("s1", "u1", "preference", "chart", status="confirmed",
                summary="任务来源的展示偏好", tags=["display.presentation"], source_ref=f"task:{original_task}",
                subject_ref=None, expires_at=None)
            presentation = record.model_dump(mode="json")
            assert (await api.get(f"/memories/{record.id}")).status_code == 200
        else:
            presentation = await prefer(api, "chart", ["display.presentation"])
        language = await prefer(api, "en", ["display.language"])
        task_id = await submit(api, "resume", goal=explicit, input_refs=[f"file:{retained}"],
                               acceptance={"checks": [{"id": "artifact_readable"}]})
        with pytest.raises(asyncio.CancelledError):
            await system.worker(worker_id="before-pause").run_once()
        interrupted = await system.tasks.get("s1", task_id)
        assert interrupted.status is TaskStatus.RUNNING and interrupted.checkpoint_ref
        assert len(model.calls) == 2
        before = model.calls[1]

        clock.advance(1)
        expected_refs = [ref(language), ref(presentation)]
        suffix = rows(language="en", presentation="chart")
        if change == "forget-revise":
            await post(api, f"/memories/{language['id']}/forget", {}, status=200)
            revised = await post(api, f"/memories/{presentation['id']}/revise",
                                 {"text": "chart_and_table", "summary": "更新后", "tags": ["display.presentation"]}, status=200)
            assert revised["version"] == 2
            expected_refs, suffix = [ref(revised)], rows(presentation="chart_and_table")
        elif change == "revoke-source":
            grants = system.policy.users["s1"]
            grants["main"] = replace(grants["main"], paths=(str(retained),))
            assert (await api.get(f"/memories/{presentation['id']}")).status_code == 404
            expected_refs, suffix = [ref(language)], rows(language="en")
        elif change == "disable":
            system = system_for(tmp_path, repos, clock, model, False)
            expected_refs, suffix = [], ""
        else:
            system = system_for(tmp_path, repos, clock, model, True)

    clock.advance(61)
    assert await system.scheduler.tick() == 1
    resumed = await system.worker(worker_id="after-pause").run_once()
    assert resumed.task_id == task_id and resumed.status is TaskStatus.SUCCEEDED, resumed
    after = model.calls[2]
    snapshot_suffix = "" if change == "old-brief" else HEADER + rows(language="en", presentation="chart")
    first_brief = before.messages[1]["content"]
    assert first_brief == (
        f"## Goal\n{explicit}\n\n## Acceptance\n- check artifact_readable\n\n## Inputs\n- file:{retained}"
        + snapshot_suffix
    )
    assert before.memory_refs == ([] if change == "old-brief" else [ref(language), ref(presentation)])
    assert after.messages[1]["content"] == first_brief.removesuffix(snapshot_suffix) + (HEADER + suffix if suffix else "")
    assert after.memory_refs == expected_refs
    before_tools = [m for m in before.messages if m["role"] in ("assistant", "tool")]
    after_tools = [m for m in after.messages if m["role"] in ("assistant", "tool")]
    assert after_tools == before_tools
    call, receipt = after_tools
    assert call["tool_calls"][0]["id"] == receipt["tool_call_id"]
    assert "completed file read" in receipt["content"]
    reads = [action for action in await repos.actions.list_for_task(task_id) if action.tool == "files.read"]
    assert len(reads) == 1

    export = tmp_path / "export"
    await TraceExporter(system.delivery).export_scope("s1", export, TraceMetadata("simulated", "scripted", "offline", "s4a"))
    trajectory, = export.glob("scope-*.json")
    trace = next(item for item in json.loads(trajectory.read_text(encoding="utf-8"))["tasks"]
                 if item["task"]["id"] == task_id)
    attempts = [call["input"]["content"]["context"] for call in trace["model_decision"]["calls"]]
    assert attempts[-1]["memory_refs"] == expected_refs
    assert {row["ref"]: row["version"] for row in trace["context"]["visible_memory"]}.items() >= {
        item: int(item.rsplit("@", 1)[1]) for item in expected_refs
    }.items()
    assert trace["context"]["calls"][-1]["features"]["main_preferences_in_context"] is (change != "disable")


async def test_display_feature_leaves_watch_observation_and_proactive_memory_read_intact(repos, tmp_path):
    clock, model = Clock(WATCH_TIME), ScriptedModelAdapter()
    off = system_for(tmp_path, repos, clock, model, False)
    on = system_for(tmp_path, repos, clock, model, True)
    path = calendar(tmp_path)
    sub = await subscribe(off, path)
    async with api_client(off) as api:
        preference = await prefer(api, "chart", ["display.presentation"])
    clock.advance(7205)
    await off.scheduler.tick()
    admission, = await repos.subscriptions.decisions("s1", sub.id)
    lease = await off.tasks.claim("watch", [RunLane.BACKGROUND])
    task = await off.tasks.get("s1", admission.task_id)
    baseline = await build_context(off, task, lease)
    candidate = await build_context(on, task, lease)
    assert candidate.model_dump_json() == baseline.model_dump_json()
    assert ref(preference) in candidate.memory_refs
    assert observation(candidate)["preferences"]["stable"][0]["text"] == "chart"

    execution = ExecutionContext(lease=lease, actor=Actor(scope_id=task.scope_id, actor_id=task.actor_id),
                                 agent_role=task.agent_role, run_lane=task.run_lane)
    outcome = await on.gateway.invoke(execution, ToolCall(tool="memory.read", args={"ref": ref(preference)},
                                                         logical_key="watch-memory"))
    assert outcome.status == "succeeded" and json.loads(outcome.summary)["text"] == "chart"
