"""S4b normal HTTP, authorization and publication regression cases."""
from __future__ import annotations

import asyncio
import csv
import io
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import CandidateResult, ExecutionContext, MemoryKind, MemoryStatus, TaskStatus, ToolCall, VerificationStatus, utcnow
from harness.runtime.messages import ANALYSIS_SUBMIT_RESULT_SPEC, ToolCallPart
from harness.runtime.models import ModelConfig, OpenAIResponsesAdapter, ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import _candidate_from_submit

from ..fakes import ACTOR, Clock
from ..unit.test_model_adapters import bundle, responses_response
from ..unit.test_repositories import OTHER, repos
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_delivery_feedback import api_client
from .test_w4_http_ops import response_json
from .test_w5_da1_analysis import LIMITS, annotated, ledger, outlet, published_archive, snapshots

pytestmark = pytest.mark.asyncio

V4 = ["chart_provenance", "query_evidence", "report_numbers"]
V5 = ["chart_provenance", "report_numbers", "analysis_time_evidence"]
SQL = "SELECT month AS period, sum(gross::DECIMAL(16,2)-refund::DECIMAL(16,2)) AS net FROM ledger GROUP BY month ORDER BY month"


def setup(path, repos, model, enabled=True, *, clock=utcnow, paths=None):
    paths = [str(path)] if paths is None else paths
    return build_system(
        HarnessConfig(artifact_root=path / "artifacts", data_version_root=path / "versions"),
        model, repos=repos, clock=clock, policy_spec={
            "features": {ACTOR.scope_id: {"main_memory_lookup": enabled}},
            "users": {who.scope_id: {role: {"paths": paths} for role in ("main", "proactive")}
                      for who in (ACTOR, OTHER)},
        },
    )


async def post(api, path, key, goal, *, version=5, enabled=True, brief=False):
    response = await api.post("/tasks", headers={"Idempotency-Key": key}, json={
        "goal": goal, "capability_ref": f"data_analysis@{version}",
        "input_refs": [f"file:{path}"] if path else [],
        "limits": LIMITS.model_dump(mode="json"),
        "acceptance": {"required_artifacts": ["analysis", "report"] if brief else ["analysis"],
                       "checks": [{"id": name} for name in (V5 if version == 5 and enabled else V4)]},
    })
    assert response.status_code == 202, response.text
    return response.json()


def result(ctx, intent=None, refs=(), *, evidence=None):
    fields = {"summary": "Analysis is ready.", "artifacts": {"analysis": written_artifact(ctx)},
              "evidence": query_refs(ctx) if evidence is None else evidence}
    if intent is not None:
        fields.update(time_intent=intent, memory_refs=list(refs))
    candidate = _candidate_from_submit(ToolCallPart(id="submit", name="submit_result", args=fields))
    return result_step(fields["summary"]).model_copy(update={"candidate": candidate})


def write(answer):
    return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown",
                                         "content": f"## Question\nSales\n\n## Answer\n{answer}\n\n## Evidence\nQueries"}))


def connect(path):
    return tool_step(("data.connect", {"path": str(path), "name": "ledger"}))


def current_steps(path, *, wrong=False):
    def answer(ctx):
        ref = query_refs(ctx)[-1]
        number = "2307.39" if wrong else "2482.61"
        return write(f"2027-03 当前净销售额 {annotated(number, outlet('mar', ref, 'net', 1, '2027-03'))}。")
    return [connect(path), tool_step(("data.query", {"sql": SQL})), answer]


def archive_steps(path, *, second_metric=False):
    def answer(ctx):
        ref = query_refs(ctx)[-1]
        return write(f"2027-03 净销售额 {annotated('2307.39', outlet('mar', ref, 'net', 1, '2027-03'))}。")
    sql = SQL.replace(" AS net FROM", " AS net, sum(gross::DECIMAL(16,2)-refund::DECIMAL(16,2)) AS unrelated FROM") if second_metric else SQL
    return [connect(path), tool_step(("data.query", {"sql": sql})), answer,
            lambda ctx: result_step("The analysis is ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]


async def archive_record(api, task_id):
    ref, body = await published_archive(api, task_id)
    memory_id = ref.removeprefix("memory:").split("@", 1)[0]
    record = await response_json(api.get(f"/memories/{memory_id}"))
    return ref, body | {"archived_at": record["record"]["created_at"]}


def history_line(ref, body, *, current=False, wrong_row=False, wrong_metric=False, bad_label=None):
    query = body["queries"][0]
    history = {"memory_ref": ref, "query_ref": query["query_ref"], "row": 0 if wrong_row else 1,
               "column": "unrelated" if wrong_metric else "net", "period": "2027-03"}
    frame = "现在" if current else "当时"
    day = "2001-01-02" if bad_label == "date" else body["archived_at"][:10]
    version = "f" * 12 if bad_label == "revision" else body["sources"][0]["sha256"][:12]
    return (f"{frame}归档于 {day}（数据版本 {version}），2027-03 净销售额 "
            f"2307.39<!-- da-history: {json.dumps(history)} -->。")


async def test_s4b_compare_verifies_versions_and_preserves_model_submit(repos, tmp_path):
    path = tmp_path / "ledger.csv"
    path.write_text("month,gross,refund\n", encoding="utf-8")
    script = ScriptedModelAdapter()
    system = setup(tmp_path, repos, script)
    async with system.lifespan(), api_client(system) as api:
        first, upload = await snapshots(api, path)
        script._script.extend(archive_steps(first["version_path"]))
        archived = await post(api, first["version_path"], "archive", "统计 2027-03 净销售额", version=4)
        await system.worker().run_once()
        ref, body = await archive_record(api, archived["task_id"])
        second = await upload(2)

        def comparison(ctx):
            current = current_steps(second["version_path"])[-1](ctx)
            answer = current.tool_calls[0].args["content"].split("## Answer\n")[1].split("\n\n## Evidence")[0]
            return write(history_line(ref, body) + "\n" + answer)

        script._script.extend([tool_step(("memory.read", {"ref": ref})),
                             *current_steps(second["version_path"])[:2], comparison,
                             lambda ctx: result(ctx, "compare", [ref])])
        queued = await post(api, second["version_path"], "compare", "把上次报告的数和现在的数并排列出，期间是 2027-03。")
        await system.worker().run_once()
        task = await system.tasks.get(ACTOR.scope_id, queued["task_id"])
        assert task.status is TaskStatus.SUCCEEDED, task.error
        verdict = (await repos.verifications.list_for_task(task.id))[-1]
        temporal = next(check for check in verdict.checks if check.id == "analysis_time_evidence")
        assert temporal.time_intent == "compare" and temporal.memory_refs == [ref]
        _, archived_current = await published_archive(api, task.id)
        assert archived_current["sources"][0]["sha256"] == second["sha256"]
        assert archived_current["chart_refs"] == [] and archived_current["report_ref"] is None
        assert archived_current["memory_refs"] == [ref]


async def test_dialogue_compares_only_the_explicitly_quoted_verified_report(repos, tmp_path):
    from harness.contracts import NotFound
    from .test_dialogue import clients, send

    path = tmp_path / "ledger.csv"
    path.touch()
    script = ScriptedModelAdapter()
    system = setup(tmp_path, repos, script)
    async with system.lifespan(), clients(system) as (api, peer, _):
        first, upload = await snapshots(api, path)
        project = (await response_json(api.post("/projects", json={"name": "合成台账"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        sid = (await response_json(api.post(f"/projects/{project}/sources", json={"path": str(path)})))["id"]
        script._script.extend([*archive_steps(first["version_path"])[:-1], lambda ctx: result(ctx, "recompute")])
        initial = await response_json(send(api, cid, "统计 2027-03 净销售额", "initial", mode="analysis", source_ids=[sid]))
        worker = system.worker()
        old = await worker.run_once()
        assert old.status == TaskStatus.SUCCEEDED
        ref, body = await archive_record(api, initial["task_id"])
        quote = initial["message_id"].replace(":user", ":assistant")
        second = await upload(2)
        goal = "把上次报告的数和现在的数并排列出，期间是 2027-03。"
        assert (await send(peer, cid, goal, "peer", mode="analysis", source_ids=[sid], reply_to=quote)).status_code == 404

        def read_selected(context):
            assert ref in context.messages[1]["content"]
            assert "memory.search" not in {tool.name for tool in context.tool_specs}
            assert "memory.read" in {tool.name for tool in context.tool_specs}
            return tool_step(("memory.read", {"ref": ref}))

        def comparison(context):
            current = current_steps(second["version_path"])[-1](context)
            answer = current.tool_calls[0].args["content"].split("## Answer\n")[1].split("\n\n## Evidence")[0]
            return write(history_line(ref, body) + "\n" + answer)

        script._script.extend([read_selected, *current_steps(second["version_path"])[:2],
                               comparison, lambda ctx: result(ctx, "compare", [ref])])
        submitted = await response_json(send(api, cid, goal, "compare", mode="analysis",
                                              source_ids=[sid], reply_to=quote))
        outcome = await worker.run_once()
        assert outcome.task_id == submitted["task_id"] and outcome.status == TaskStatus.SUCCEEDED, outcome.error
        check = next(c for c in (await repos.verifications.list_for_task(outcome.task_id))[-1].checks
                     if c.id == "analysis_time_evidence")
        assert check.time_intent == "compare" and check.memory_refs == [ref]
        _, new = await published_archive(api, outcome.task_id)
        assert new["sources"][0]["sha256"] == second["sha256"] != body["sources"][0]["sha256"]
        assert "2307.39" in new["answer"] and "2482.61" in new["answer"]
        timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
        assert "2307.39" in next(item["text"] for item in timeline["items"] if item["id"] == quote)

        independent = await response_json(send(api, cid, "只读本次净销售额", "without-quote",
                                               mode="analysis", source_ids=[sid]))
        unquoted_task = await system.tasks.get(ACTOR.scope_id, independent["task_id"])
        with pytest.raises(NotFound):
            await system.main_memories.resolve(unquoted_task, ref)


HISTORY_GOAL = "上次那份报告里 2027-03 净销售额是多少？"


@pytest.mark.parametrize(("visible", "period", "citation", "accepted"), [
    ("历史值按归档查询范围", None, "current", True),
    ("历史值", None, "current", False),
    ("历史值按归档查询范围 2028 年", None, "current", False),
    ("历史值按归档查询范围 2028-03", ("2028", 3), "current", False),
    ("历史值按归档查询范围", None, "2027-03", False),
    ("历史值 2027-03", ("2027", 3), "2027-03", True),
    ("历史值 2028-03", ("2028", 3), "2027-03", False),
    ("历史值 2028-03-08", ("2028", 3, 8), "2028-03-08", True),
    ("历史值 2028-03-08", ("2028", 3, 8), "2028-03-07", False),
    ("历史值 2028-03-08", ("2028", 3, 8), "2028-03", False),
])
async def test_historical_period_keeps_a_noncalendar_archive_label_verifiable(visible, period, citation, accepted):
    from harness.results.checkers.analysis_time import _historical_period_matches

    assert _historical_period_matches(period, citation, visible) is accepted


@pytest.mark.parametrize("goal,intent,shown,failed_check", [
    pytest.param("接着上次那份 3 月分析看渠道", "recompute", "current", None, id="continue"),
    pytest.param("基于之前的销售分析，按渠道重新拆分同一期间", "recompute", "channels", None,
                 id="group-by-channel"),
    pytest.param("参考之前的销售分析，只对照本轮各渠道的净销", "recompute", "current", None,
                 id="compare-within-current-version"),
    pytest.param("把上次那份报告用新口径算一下", "recompute", "current", None, id="new-definition"),
    pytest.param("上次 3 月销售额现在怎么样了", "compare", "both", None, id="follow-up-with-comparison"),
    pytest.param("上次报告的净额是多少，现在的净额又是多少？", "compare", "both", None,
                 id="two-questions-two-sides"),
    pytest.param("上次报告的净额是多少，现在的净额又是多少？", "recompute", "current",
                 "analysis_time_evidence", id="two-questions-missing-history"),
    pytest.param("上次 3 月是多少，现在呢？", "compare", "both", None, id="elliptical-current-question"),
    pytest.param("上次 3 月是多少，现在呢？", "recompute", "current",
                 "analysis_time_evidence", id="elliptical-question-missing-history"),
    pytest.param("上次 3 月是多少，现在呢？", "historical", "history",
                 "analysis_time_evidence", id="elliptical-question-missing-current"),
    pytest.param("接着前一次报告，现在这段时间表现如何？", "historical", "history",
                 "analysis_time_evidence", id="ambiguous-cannot-use-history-alone"),
    pytest.param("只看上次报告，不要给我现在的数", "historical", "history", None, id="exclude-current"),
    pytest.param("只看上次报告，不要给我现在的数", "compare", "both", "analysis_time_evidence",
                 id="extra-current-is-excluded"),
    pytest.param("看上次报告当时是怎样拆分渠道的，只复述原报告", "historical", "history", None,
                 id="restate-the-archived-breakdown"),
    pytest.param("请只告诉我上次那份月报当时怎么按渠道分组，不需要再计算", "historical", "history", None,
                 id="restate-with-an-explicit-computation-exclusion"),
    pytest.param("沿用上次报告的口径，只给我当前的净额，别列出当时的数值", "recompute", "current", None,
                 id="exclude-history"),
    pytest.param("沿用上次报告的口径，只给我当前的净额，别列出当时的数值", "compare", "both",
                 "analysis_time_evidence", id="extra-history-is-excluded"),
    pytest.param("对照上回归档的净额和本轮数据的净额，分别列出来", "compare", "both", None,
                 id="explicit-comparison"),
    pytest.param("只用当前口径，分别列出上次报告和本轮的数据", "compare", "both", None,
                 id="limit-method-not-the-output"),
    pytest.param("对照上回归档的净额和本轮数据的净额，分别列出来", "recompute", "current",
                 "analysis_time_evidence", id="required-history-cannot-be-omitted"),
    pytest.param("对照上回归档的净额和本轮数据的净额，分别列出来", "historical", "history",
                 "analysis_time_evidence", id="required-current-cannot-be-omitted"),
    pytest.param("对照上回归档的净额和本轮数据的净额，分别列出来", "compare", "query-without-history-value",
                 "report_numbers", id="comparison-label-needs-a-historical-value"),
    pytest.param("对照上回归档的净额和本轮数据的净额，分别列出来", "compare", "query-without-current-value",
                 "report_numbers", id="comparison-label-needs-a-current-value"),
])
async def test_s4b_time_intent_follows_the_requested_output(repos, tmp_path, goal, intent, shown, failed_check):
    path = tmp_path / "ledger.csv"
    path.write_text("month,gross,refund\n", encoding="utf-8")
    script = ScriptedModelAdapter()
    system = setup(tmp_path, repos, script)
    async with system.lifespan(), api_client(system) as api:
        first, upload = await snapshots(api, path)
        script._script.extend(archive_steps(first["version_path"]))
        archived = await post(api, first["version_path"], "archive", "统计 2027-03 净销售额", version=4)
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        ref, body = await archive_record(api, archived["task_id"])
        second = await upload(2)
        refs = [ref] if intent in {"historical", "compare"} or shown == "channels" else []
        if refs:
            script._script.append(tool_step(("memory.read", {"ref": ref})))
        if shown == "channels":
            assert body["queries"][0]["columns"] == ["period", "net"]
            totals: dict[str, Decimal] = {}
            for row in csv.DictReader(io.StringIO(ledger(2).decode("utf-8"))):
                if row["month"] == "2027-03":
                    channel = row["channel"]
                    totals[channel] = totals.get(channel, Decimal(0)) + Decimal(row["gross"]) - Decimal(row["refund"])
            sql = (
                "SELECT month AS period, channel, sum(gross::DECIMAL(16,2)-refund::DECIMAL(16,2)) AS net "
                "FROM ledger WHERE month = '2027-03' GROUP BY month, channel ORDER BY month, channel"
            )
            script._script.extend([connect(second["version_path"]), tool_step(("data.query", {"sql": sql}))])
        elif shown != "history":
            script._script.extend(current_steps(second["version_path"])[:2])

        def channel_lines(query_ref):
            return [
                f"2027-03 当前 {channel} 渠道净销售额 "
                f"{annotated(str(net), outlet(channel, query_ref, 'net', index, '2027-03'))}。"
                for index, (channel, net) in enumerate(sorted(totals.items()))
            ]

        def answer(ctx):
            if shown == "channels":
                return write("\n".join(channel_lines(query_refs(ctx)[-1])))
            lines = []
            if shown in {"history", "both", "query-without-current-value"}:
                lines.append(history_line(ref, body))
            if shown in {"current", "both", "query-without-history-value"}:
                cited = annotated("2482.61", outlet("mar", query_refs(ctx)[-1], "net", 1, "2027-03"))
                lines.append(f"2027-03 当前净销售额 {cited}。")
            return write("\n".join(lines))

        script._script.extend([answer, lambda ctx: result(ctx, intent, refs)])
        queued = await post(api, second["version_path"], "follow-up", goal)
        await system.worker().run_once()
        task = await system.tasks.get(ACTOR.scope_id, queued["task_id"])
        verdict = (await repos.verifications.list_for_task(task.id))[-1]
        checks = {check.id: check for check in verdict.checks}
        if failed_check:
            assert task.status is TaskStatus.FAILED and task.result_ref is None
            assert checks[failed_check].status is VerificationStatus.FAILED, verdict
        else:
            assert task.status is TaskStatus.SUCCEEDED and task.result_ref, task.error
            assert checks["analysis_time_evidence"].time_intent == intent
            assert checks["report_numbers"].status is VerificationStatus.PASSED
            if shown == "channels":
                query_ref, = checks["analysis_time_evidence"].evidence_refs
                _, published = await published_archive(api, task.id)
                query, = published["queries"]
                assert query["query_ref"] == query_ref and query["columns"] == ["period", "channel", "net"]
                assert [(period, channel, Decimal(str(net))) for period, channel, net in query["values"]] == [
                    ("2027-03", channel, net) for channel, net in sorted(totals.items())
                ]
                assert published["answer"].splitlines() == channel_lines(query_ref)


@pytest.mark.parametrize("goal,case", [
    ("只回看上次报告的数字，不要重算当前数据。2027-03 净销售额是多少？", "pure-history"),
    ("现在 2027-03 净销售额是多少？", "current-goal"),
    ("2027-03 净销售额是多少？", "ambiguous-goal"),
    (HISTORY_GOAL, "wrong-row"),
    (HISTORY_GOAL, "wrong-metric"),
    (HISTORY_GOAL, "current-wording"),
    (HISTORY_GOAL, "wrong-date"),
    (HISTORY_GOAL, "wrong-revision"),
], ids=["pure-history", "current-goal", "ambiguous-goal", "wrong-row", "wrong-metric", "current-wording",
        "wrong-date", "wrong-revision"])
async def test_s4b_historical_does_not_pass_as_current(repos, tmp_path, goal, case):
    path = tmp_path / "ledger.csv"
    path.write_text("month,gross,refund\n", encoding="utf-8")
    script = ScriptedModelAdapter()
    system = setup(tmp_path, repos, script)
    async with system.lifespan(), api_client(system) as api:
        first, upload = await snapshots(api, path)
        script._script.extend(archive_steps(first["version_path"], second_metric=case == "wrong-metric"))
        archived = await post(api, first["version_path"], "archive", "统计 2027-03 净销售额", version=4)
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        ref, body = await archive_record(api, archived["task_id"])
        second = await upload(2)
        line = history_line(
            ref, body, current=case == "current-wording", wrong_row=case == "wrong-row",
            wrong_metric=case == "wrong-metric", bad_label=case.removeprefix("wrong-"),
        )
        script._script.extend([tool_step(("memory.read", {"ref": ref})), write(line),
                               lambda ctx: result(ctx, "historical", [ref])])
        queued = await post(api, second["version_path"], "history", goal)
        await system.worker().run_once()
        task = await system.tasks.get(ACTOR.scope_id, queued["task_id"])
        assert (task.status is TaskStatus.SUCCEEDED) == (case == "pure-history"), task.error
        if case == "pure-history":
            assert task.result_ref
            assert all(action.tool != "data.query" for action in await repos.actions.list_for_task(task.id))
        else:
            assert task.status is TaskStatus.FAILED and task.result_ref is None
            if case == "wrong-metric":
                assert "archived answer's cited cell" in task.error.message


@pytest.mark.parametrize("enabled", [True, False])
async def test_s4b_fact_scope_and_feature_gate(repos, tmp_path, enabled):
    source_a, source_b = tmp_path / "a.csv", tmp_path / "b.csv"
    source_a.write_text("net\n3\n", encoding="utf-8")
    source_b.write_text("net\n5\n", encoding="utf-8")
    system = setup(tmp_path, repos, ScriptedModelAdapter(), enabled)
    for other in ("analysis_watch@1", "personal_watch@1"):
        assert not system.policy.check_tool("memory.read", scope_id=ACTOR.scope_id, role="main",
                                            tool_policy_ref="main_tools@1", capability_ref=other).allowed
    async with system.lifespan(), api_client(system) as api:
        unregistered = await api.post("/memories", json={
            "kind": "fact", "text": "Unregistered policy", "summary": "Unregistered policy",
            "source_refs": [f"file:{source_a}"],
        })
        assert unregistered.status_code == 400
        assert "fact source_refs are unavailable" in unregistered.text
        for key, source in [("scope-a", source_a), ("scope-b", source_b)]:
            registered = await api.put("/datasets/versions", params={"source_path": str(source)},
                                       headers={"Idempotency-Key": key}, content=source.read_bytes())
            assert registered.status_code == 202, registered.text

        async def fact(summary, source=None, status="confirmed"):
            content = {"kind": "fact", "text": summary, "summary": summary, "status": status}
            if source:
                content["source_refs"] = [f"file:{source}"]
            accepted = await api.post("/memories", json=content)
            assert accepted.status_code == 201, accepted.text
            return accepted.json()

        a = await fact("SCOPE-A shared policy", source_a)
        await fact("SCOPE-B shared policy", source_b)
        await fact("LEGACY shared policy")
        candidate = await fact("CANDIDATE shared policy", source_a, "candidate")
        await response_json(api.post("/memories", json={
            "kind": "preference", "text": "PREFERENCE shared", "summary": "PREFERENCE shared",
        }))
        foreign = await system.memory.remember(
            OTHER.scope_id, OTHER.actor_id, MemoryKind.FACT, "FOREIGN shared",
            status=MemoryStatus.CONFIRMED, summary="FOREIGN shared", tags=[], source_ref="user:other",
            subject_ref=a["subject_ref"], expires_at=None,
        )
        revision = await response_json(api.post(f"/memories/{a['id']}/revise", json={
            "text": "active revised policy", "summary": "ACTIVE shared policy", "tags": [],
        }))
        ref = f"memory:{revision['id']}@{revision['version']}"
        assert revision["version"] == 2

        queued = await post(api, source_a, "scope", "按已确认的口径查看当前销售", enabled=enabled)
        lease = await system.tasks.claim("scope", [queued["run_lane"]])
        ctx = ExecutionContext(lease=lease, actor=ACTOR, agent_role=queued["agent_role"], run_lane=queued["run_lane"])
        call = ToolCall(tool="memory.search", args={"query": "shared", "kinds": ["fact", "episode", "result"]},
                        logical_key="search")
        found = await system.gateway.invoke(ctx, call)
        if not enabled:
            assert found.status == "denied"
            return
        assert found.status == "succeeded", found
        summaries = json.loads(found.summary)
        assert [row["ref"] for row in summaries] == [ref]
        filtered = await system.gateway.invoke(ctx, ToolCall(tool="memory.search", args={
            "query": "shared", "kinds": ["episode", "preference", "result"],
        }, logical_key="excluded-kinds"))
        assert filtered.summary == "[]"
        for key, invalid in [("v1", f"memory:{a['id']}@1"),
                             ("candidate", f"memory:{candidate['id']}@1"),
                             ("foreign", f"memory:{foreign.id}@1")]:
            denied = await system.gateway.invoke(ctx, ToolCall(tool="memory.read", args={"ref": invalid}, logical_key=key))
            assert denied.error.code == "not_found" and "shared" not in denied.summary
        direct = ToolCall(tool="memory.read", args={"ref": ref}, logical_key="read")
        assert (await system.gateway.invoke(ctx, direct)).status == "succeeded"
        await response_json(api.post(f"/memories/{revision['id']}/forget"))
        replay = await system.gateway.invoke(ctx, direct)
        assert replay.error.code == "not_found" and "ACTIVE" not in replay.summary


async def test_s4b_structured_adapter_fields():
    client = ResponsesScript([wire_call("submit", "submit_result", {
        "summary": "A finished report", "time_intent": "compare", "memory_refs": ["memory:mem_" + "a" * 32 + "@1"],
    })])
    step = await wire_adapter(client).next_step(bundle([], tools=[ANALYSIS_SUBMIT_RESULT_SPEC]))
    assert step.candidate.time_intent == "compare" and len(step.candidate.memory_refs) == 1
    assert set(CandidateResult(summary="legacy").model_dump()) == {
        "summary", "artifact_refs", "evidence_refs", "required_action_receipts",
    }

def report_ref(ctx):
    return next((line.removeprefix("report_ref: ") for text in tool_texts(ctx)
                 for line in text.splitlines() if line.startswith("report_ref: ")), None)


@pytest.mark.parametrize("bad_label", [None, "date", "revision"], ids=["source-ok", "source-date", "source-revision"])
async def test_s4b_historical_brief_source_metadata(repos, tmp_path, bad_label):
    path = tmp_path / "ledger.csv"
    path.touch()
    script = ScriptedModelAdapter()
    system = setup(tmp_path, repos, script)
    async with system.lifespan(), api_client(system) as api:
        first, _ = await snapshots(api, path)
        script._script.extend(archive_steps(first["version_path"]))
        archived = await post(api, first["version_path"], "archive", "March sales snapshot", version=4)
        await system.worker().run_once()
        ref, body = await archive_record(api, archived["task_id"])
        line = history_line(ref, body, bad_label=bad_label)

        def submit(ctx):
            outcome = result(ctx, "historical", [ref])
            published = report_ref(ctx)
            if bad_label:
                assert published is None
                assert any("state the archived date and data version" in text for text in tool_texts(ctx))
            else:
                outcome.candidate.artifact_refs["report"] = published
            return outcome

        script._script.extend([
            tool_step(("memory.read", {"ref": ref})),
            tool_step(("reports.render", {"title": "Historical results", "sections": [{"type": "narrative", "text": line}]})),
            write(history_line(ref, body)),
            submit,
        ])
        task = await post(api, None, "history-brief", "上次报告里 2027-03 净销是多少？请给简报。", brief=True)
        completed = await system.worker().run_once()
        assert completed.committed and completed.status == (TaskStatus.FAILED if bad_label else TaskStatus.SUCCEEDED)
        html = [meta for meta in await repos.artifacts.list_for_task(ACTOR.scope_id, task["task_id"])
                if meta.media_type == "text/html"]
        if bad_label:
            assert html == []
        else:
            metadata, = html
            assert f"task:{archived['task_id']}" in metadata.source_refs
            rendered = (await api.get(f"/artifacts/{metadata.id}")).text
            assert body["archived_at"][:10] in rendered and body["sources"][0]["sha256"][:12] in rendered
            assert "2307.39" in rendered and "da-history" not in rendered


@pytest.mark.parametrize("output", ["markdown", "brief"])
@pytest.mark.parametrize(("case", "expected"), [
    ("single", True),
    ("late-correct", True),
    ("late-wrong", False),
    ("late-extra", False),
    ("late-unlabeled", False),
    ("multi-complete", True),
    ("multi-partial", False),
    ("legacy-unlocked", False),
], ids=["single", "late-correct", "late-wrong", "late-extra", "late-unlabeled",
        "multi-complete", "multi-partial", "legacy-unlocked"])
async def test_s4b_historical_version_labels_follow_the_cited_query(repos, tmp_path, output, case, expected):
    sales, regions = tmp_path / "sales.csv", tmp_path / "regions.csv"
    sales.write_bytes(ledger())
    regions.write_text("month,region\n2027-02,north\n2027-03,north\n", encoding="utf-8")
    connect_regions = tool_step(("data.connect", {"path": str(regions), "name": "regions"}))
    joined = case.startswith("multi-")
    old = case == "legacy-unlocked"
    select_query = case == "late-correct" and output == "markdown"
    row = 0 if old else 1
    joined_sql = (
        "SELECT sales.month AS period, sum(gross::DECIMAL(16,2)-refund::DECIMAL(16,2)) AS net "
        "FROM ledger AS sales JOIN regions ON sales.month=regions.month GROUP BY sales.month ORDER BY sales.month"
    )
    sql = joined_sql if joined else (SQL.replace(" GROUP BY", " WHERE month='2027-03' GROUP BY") if old else SQL)

    def archive_answer(ctx):
        refs = query_refs(ctx)
        assert len(refs) == (2 if select_query else 1), tool_texts(ctx)
        ref = outlet("archive", refs[0], "net", row, "2027-03")
        return write(f"2027-03 净销售额 {annotated('2307.39', ref)}。")

    steps = [connect(sales)]
    if joined:
        steps.append(connect_regions)
    steps.append(tool_step(("data.query", {"sql": sql})))
    if case.startswith("late-"):
        steps.append(connect_regions)
    if select_query:
        steps.append(tool_step(("data.query", {"sql": joined_sql})))
    steps.extend([archive_answer, lambda ctx: result(ctx)])
    model = ScriptedModelAdapter(steps)
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        inputs = [f"file:{sales}"]
        if joined or case.startswith("late-"):
            inputs.append(f"file:{regions}")
        archived_task = await response_json(api.post("/tasks", headers={"Idempotency-Key": "source-archive"}, json={
            "capability_ref": "data_analysis@2" if old else "data_analysis@4",
            "goal": "Archive March sales totals", "input_refs": inputs, "limits": LIMITS.model_dump(mode="json"),
            "acceptance": {"required_artifacts": ["analysis"],
                           "checks": [{"id": name} for name in (["query_evidence"] if old else V4)]},
        }))
        first = await system.worker().run_once()
        assert first.status is TaskStatus.SUCCEEDED, first.error
        ref, archive = await archive_record(api, archived_task["task_id"])
        query, *other_queries = archive["queries"]
        assert "source_versions" not in query  # Same shape as previously persisted v4 archives.
        hashes = {Path(item["path"]).name: item["sha256"] for item in archive["sources"]}
        a = hashes[sales.name][:12]
        b = hashes.get(regions.name, "")[:12]
        evidence = await response_json(api.get(f"/artifacts/{query['query_ref']}"))
        if old:
            assert "source_versions" not in evidence
        else:
            assert evidence["source_versions"] == ({str(sales): hashes[sales.name], str(regions): hashes[regions.name]}
                                                  if joined else {str(sales): hashes[sales.name]})

        citation = {"memory_ref": ref, "query_ref": query["query_ref"], "row": row, "column": "net", "period": "2027-03"}
        field = "数据版本"
        chosen = b if case in {"late-wrong", "late-unlabeled"} else a
        if case == "late-correct":
            chosen = hashes[sales.name]
        if case in {"late-extra", "multi-complete"}:
            chosen = f"{a}、{b}"
        if case == "multi-complete" and output == "markdown":
            field, chosen = "data versions", f"{a}, {b}"
        outside = f"{a} " if case == "late-unlabeled" else ""

        def line(versions, prefix=""):
            return (f"当时归档于 {archive['archived_at'][:10]}（{field} {versions}），{prefix}2027-03 净销售额 "
                    f"2307.39<!-- da-history: {json.dumps(citation)} -->。")

        def submit(ctx):
            outcome = result(ctx, "historical", [ref])
            if rendered := report_ref(ctx):
                outcome.candidate.artifact_refs["report"] = rendered
            return outcome

        model._script.append(tool_step(("memory.read", {"ref": ref})))
        if select_query:
            model._script.append(tool_step(("memory.read", {"ref": ref, "query_ref": query["query_ref"]})))
        if output == "brief":
            model._script.append(tool_step(("reports.render", {"title": "Historical results",
                "sections": [{"type": "narrative", "text": line(chosen, outside)}]})))
            correct = f"{a}、{b}" if joined else a
            model._script.append(write(line(correct)))
        else:
            model._script.append(write(line(chosen, outside)))
        model._script.append(submit)

        queued = await post(api, None, "history-source-version", HISTORY_GOAL, brief=output == "brief")
        finished = await system.worker().run_once()
        assert finished.status is (TaskStatus.SUCCEEDED if expected else TaskStatus.FAILED), finished.error
        task = await system.tasks.get(ACTOR.scope_id, queued["task_id"])
        read_results = [json.loads(message.splitlines()[1]) for message in tool_texts(model.calls[-1])
                        if '"query_source_versions":' in message]
        versions = sorted([a, b]) if joined else ([a] if not old else None)
        expected_map = {query["query_ref"]: versions}
        if select_query:
            second, = other_queries
            assert len(read_results) == 2
            assert read_results[0]["query_source_versions"] == expected_map | {second["query_ref"]: sorted([a, b])}
            assert read_results[1]["query_source_versions"] == expected_map
            assert "text" in read_results[0] and "text" not in read_results[1]
        else:
            snapshot, = read_results
            assert snapshot["query_source_versions"] == expected_map
        if not expected and output == "markdown":
            reason = "cannot confirm the cited query's locked data versions" if old else "the cited query's locked data versions"
            assert reason in task.error.message, task.error
        if output == "brief":
            html = [meta for meta in await repos.artifacts.list_for_task(ACTOR.scope_id, task.id)
                    if meta.media_type == "text/html"]
            assert len(html) == int(expected)
            if not expected:
                reason = "cannot confirm the cited query's locked data versions" if old else "the cited query's locked data versions"
                assert any(reason in message for message in tool_texts(model.calls[-1]))


@pytest.mark.parametrize("case", ["apply-fact", "explicit-rule", "old-number", "forgotten", "publication-race"])
async def test_s4b_current_values_and_fact_publication(repos, tmp_path, monkeypatch, case):
    path = tmp_path / "ledger.csv"
    path.touch()
    script = ScriptedModelAdapter()
    system = setup(tmp_path, repos, script)
    async with system.lifespan(), api_client(system) as api:
        first, upload = await snapshots(api, path)
        if case == "old-number":
            archived_task = await post(api, first["version_path"], "archive", "2027-03 销售额", version=4)
            script._script.extend(archive_steps(first["version_path"]))
            await system.worker().run_once()
            previous, _ = await archive_record(api, archived_task["task_id"])
        second = await upload(2)
        fact = await response_json(api.post("/memories", json={
            "kind": "fact", "text": "净销售额为毛额扣减退款", "summary": "已确认的净销口径",
            "source_refs": [f"file:{path}"],
        }))
        fact_ref = f"memory:{fact['id']}@{fact['version']}"
        explicit = case == "explicit-rule"
        terms = list(csv.DictReader(io.StringIO(ledger(2).decode("utf-8"))))
        independently_computed = sum(Decimal(row["gross"]) - (0 if explicit else Decimal(row["refund"]))
                                     for row in terms if row["month"] == "2027-03")
        sql = SQL.replace("-refund::DECIMAL(16,2)", "") if explicit else SQL
        goal = "这次不扣退款，当前 2027-03 销售额多少？" if explicit else (
            "沿用上次报告的口径，重新计算当前净销售额。期间是 2027-03。"
        )

        def answer(ctx):
            amount = "2307.39" if case == "old-number" else str(independently_computed)
            return write(f"2027-03 净销售额 {annotated(amount, outlet('mar', query_refs(ctx)[-1], 'net', 1, '2027-03'))}。")

        if case in {"forgotten", "publication-race"}:
            # Intercept the commit before the service recheck or after the
            # service recheck and before the repository transaction.
            target = system.tasks if case == "forgotten" else repos.tasks
            owner = type(target)
            original = owner.commit

            async def forget_then_commit(self, lease, outcome, *args, **kwargs):
                if self is target:
                    verdict = await repos.verifications.get(outcome.verification_ref)
                    assert verdict.status is VerificationStatus.PASSED
                    await response_json(api.post(f"/memories/{fact['id']}/forget"))
                return await original(self, lease, outcome, *args, **kwargs)

            monkeypatch.setattr(owner, "commit", forget_then_commit)

        script._script.extend([
            tool_step(("memory.read", {"ref": fact_ref})),
            *([tool_step(("memory.read", {"ref": previous}))] if case == "old-number" else []),
            connect(second["version_path"]), tool_step(("data.query", {"sql": sql})), answer,
            lambda ctx: result(ctx, "recompute", [] if explicit else [fact_ref]),
        ])
        queued = await post(api, second["version_path"], "current", goal)
        await system.worker().run_once()
        task = await response_json(api.get(f"/tasks/{queued['task_id']}"))
        if case in {"apply-fact", "explicit-rule"}:
            assert task["status"] == "succeeded", task["error"]
            current, = [c for c in (await repos.verifications.list_for_task(queued["task_id"]))[-1].checks
                        if c.id == "analysis_time_evidence"]
            assert current.time_intent == "recompute" and current.memory_refs == ([] if explicit else [fact_ref])
            fact_after = await response_json(api.get(f"/memories/{fact['id']}"))
            assert fact_after["record"]["version"] == fact["version"] == 1
            assert fact_after["text"] == "净销售额为毛额扣减退款"
        else:
            assert task["status"] == "failed" and task["result_ref"] is None
            assert task["error"]["code"] == "verification_failed"
            message = "displayed number does not match" if case == "old-number" else "referenced memory"
            assert message in task["error"]["message"]


async def test_s4b_disabled_v5_sends_the_legacy_pack(repos, tmp_path):
    path = tmp_path / "ledger.csv"
    path.touch()
    script = ScriptedModelAdapter()
    system = setup(tmp_path, repos, script, enabled=False)
    async with system.lifespan(), api_client(system) as api:
        first, _ = await snapshots(api, path)
        first_contexts = []
        for version in (4, 5):
            start = len(script.calls)
            script._script.extend(archive_steps(first["version_path"]))
            task = await post(api, first["version_path"], f"v{version}", "March sales snapshot",
                              version=version, enabled=False)
            outcome = await system.worker().run_once()
            assert outcome.status is TaskStatus.SUCCEEDED, outcome.error
            trace = await response_json(api.get(f"/tasks/{task['task_id']}/trace"))
            check, = [s for s in trace["steps"] if s["type"] == "verification_recorded"]
            assert check["checks"]["query_evidence"] == "passed" and "analysis_time_evidence" not in check["checks"]
            first_contexts.append(script.calls[start])
        legacy, fallback = first_contexts
        assert fallback.tool_specs == legacy.tool_specs and fallback.messages == legacy.messages
        assert {"memory.search", "memory.read"}.isdisjoint(tool.name for tool in fallback.tool_specs)
        submit, = [tool for tool in fallback.tool_specs if tool.name == "submit_result"]
        assert {"time_intent", "memory_refs"}.isdisjoint(submit.input_schema["properties"])


class ResponsesScript:
    def __init__(self, steps):
        self.responses = self
        self.steps = steps
        self.requests = []

    async def create(self, **request):
        index = len(self.requests)
        self.requests.append(request)
        step = self.steps[index]
        if isinstance(step, BaseException):
            raise step
        return step(request) if callable(step) else step


def wire_call(call_id, tool, args, *, native_reasoning=None):
    items = []
    if native_reasoning:
        items.append({"type": "reasoning", "id": f"r_{call_id}", "summary": [], "encrypted_content": native_reasoning})
    items.append({
        "type": "function_call", "id": f"f_{call_id}", "call_id": call_id, "name": tool,
        "arguments": json.dumps(args, ensure_ascii=False), "status": "completed",
    })
    return responses_response(items)


def wire_adapter(client):
    return OpenAIResponsesAdapter(ModelConfig(provider="openai", model="gpt-6.2-sol", reasoning_effort="low"), client=client)


async def test_s4b_restore_with_revoked_archive_keeps_wire_pairs(repos, tmp_path):
    old, new = tmp_path / "previous", tmp_path / "current"
    old.mkdir()
    new.mkdir()
    source, permitted_file = old / "archive.csv", new / "notes.txt"
    source.touch()
    permitted_file.write_text("independent receipt kept", encoding="utf-8")
    version_dir = str(tmp_path / "versions")
    clock = Clock(utcnow())
    seed = ScriptedModelAdapter()
    system = setup(tmp_path, repos, seed, clock=clock, paths=[str(old), str(new), version_dir])
    marker = "archive-origin-sentinel"
    async with system.lifespan(), api_client(system) as api:
        first, _ = await snapshots(api, source)
        seed._script.extend(archive_steps(first["version_path"]))
        archived = await post(api, first["version_path"], "archive", f"March sales snapshot {marker}", version=4)
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        archive, _ = await archive_record(api, archived["task_id"])

        client = ResponsesScript([
            wire_call("independent", "files_read", {"path": str(permitted_file)}),
            wire_call("search", "memory_search", {"query": "March", "kinds": ["analysis"]}),
            wire_call("archive", "memory_read", {"ref": archive}),
            wire_call("dependent", "artifacts_write", {"name": "partial", "media_type": "text/plain", "content": marker},
                      native_reasoning=marker),
            asyncio.CancelledError(),
            wire_call("finish", "submit_result", {"summary": "The saved report is unavailable.", "time_intent": "historical"}),
        ])
        system.runner._model = wire_adapter(client)
        pending = await post(api, None, "resumable", "请回看当时归档的那份历史报告。")
        with pytest.raises(asyncio.CancelledError):
            await system.worker().run_once()
        assert marker in json.dumps(client.requests[-1], ensure_ascii=False)
        task = await system.tasks.get(ACTOR.scope_id, pending["task_id"])
        assert task.status is TaskStatus.RUNNING and task.checkpoint_ref

        grants = system.policy.users[ACTOR.scope_id]
        grants["main"] = replace(grants["main"], paths=(str(new), version_dir))
        # Keep access to physical snapshots. Removing only the logical source
        # must still hide the archive and any saved model text derived from it.
        assert system.policy.check_path(Path(first["version_path"]), scope_id=ACTOR.scope_id, role="main").allowed
        clock.advance(system.config.lease_ttl_sec + 1)
        await system.scheduler.tick()
        assert (await system.tasks.get(ACTOR.scope_id, task.id)).status is TaskStatus.QUEUED
        completed = await system.worker().run_once()
        assert completed.committed and completed.status is TaskStatus.FAILED
        restored = client.requests[-1]["input"]
        assert marker not in json.dumps(restored, ensure_ascii=False)
        calls = [item.get("call_id") for item in restored if item.get("type") == "function_call"]
        replies = {item.get("call_id"): item["output"] for item in restored if item.get("type") == "function_call_output"}
        assert calls == ["independent", "search", "archive", "dependent"] and set(calls) == replies.keys()
        assert "independent receipt kept" in replies["independent"]
        assert "not_found" in replies["archive"] and "unavailable" in replies["dependent"]
