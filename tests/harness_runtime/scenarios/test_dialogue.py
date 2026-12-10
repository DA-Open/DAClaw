"""Normal API contracts for ordered, private and revocable dialogue."""
import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest

from harness.api.app import create_app
from harness.api.auth import TokenAuth, token_digest
from harness.contracts import RunLane, TaskStatus, utcnow
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from ..fakes import ACTOR, Clock
from ..int1_kit import PilotScript
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs
from .test_w4_http_ops import response_json
from .test_w5_da1_analysis import annotated, outlet, published_archive, query_rows, rendered_ref
from .test_w6_s4b_memory import result, setup, write
from .test_w7_data_transform import pipeline, submit, upload

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def clients(system):
    tokens = [
        ("first", ACTOR.scope_id, ACTOR.actor_id),
        ("same-scope", ACTOR.scope_id, "other-actor"),
        ("other-scope", "different-scope", "other-actor"),
    ]
    auth = TokenAuth([{"sha256": token_digest(token), "scope_id": scope, "actor_id": actor}
                      for token, scope, actor in tokens])
    app = create_app(system, auth)
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                          headers={"Authorization": "Bearer first"}) as first,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                          headers={"Authorization": "Bearer same-scope"}) as same,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                          headers={"Authorization": "Bearer other-scope"}) as other,
    ):
        yield first, same, other


async def send(api, cid, text, key, **values):
    return await api.post(f"/conversations/{cid}/messages", headers={"Idempotency-Key": key},
                          json={"text": text, **values})


async def page(api, cid, **params):
    return await response_json(api.get(f"/conversations/{cid}/messages", params=params))


async def test_private_dara_order_idempotency_delta_and_clear(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, same, other):
        daras = await asyncio.gather(*(response_json(api.get("/conversations/dara")) for _ in range(4)))
        cid = daras[0]["id"]
        assert {row["id"] for row in daras} == {cid}
        assert (await response_json(same.get("/conversations/dara")))["id"] != cid
        assert (await response_json(other.get("/conversations/dara")))["id"] != cid
        assert (await same.get(f"/conversations/{cid}/messages")).status_code == 404
        assert (await other.get(f"/conversations/{cid}/messages")).status_code == 404
        empty = await page(api, cid)
        outcomes = await asyncio.gather(*(response_json(send(api, cid, "my code color is amber", "shared-key"))
                                          for _ in range(4)))
        first = outcomes[0]
        assert outcomes == [first] * 4
        assert (await send(api, cid, "changed", "shared-key")).status_code == 409
        second = await response_json(send(api, cid, "what did I tell you?", "second", reply_to=first["message_id"]))
        lease = await system.tasks.claim("held", [RunLane.FOREGROUND])
        assert lease.task_id == first["task_id"]
        assert await system.tasks.claim("follower", [RunLane.FOREGROUND]) is None

        def followup(ctx):
            assert "my code color is amber" in str(ctx.messages) and "Noted amber." in str(ctx.messages)
            assert "what did I tell you?" in str(ctx.messages)
            return result_step("You said amber.")

        model._script.extend([result_step("Noted amber."), followup])
        assert (await system.worker()._run(lease)).status is TaskStatus.SUCCEEDED
        assert (await system.worker().run_once()).task_id == second["task_id"]
        latest = await page(api, cid, limit=1)
        assert latest["items"][-1]["text"] == "You said amber."
        older = await page(api, cid, before=latest["before"], limit=1)
        assert [item["id"] for item in older["items"]] == [first["message_id"], first["reply_id"]]
        delta = await page(api, cid, after=empty["after"], limit=1)
        assert delta["has_more"] and len(delta["items"]) == 2
        more = await page(api, cid, after=delta["after"])
        assert [item["id"] for item in more["items"]] == [second["message_id"], second["reply_id"]]
        search = await response_json(api.get(f"/conversations/{cid}/search", params={"q": "amber"}))
        assert [item["user"]["id"] for item in search["items"]] == [first["message_id"]]
        ref = latest["items"][-1]["result_ref"]
        for path in (f"/tasks/{second['task_id']}", f"/tasks/{second['task_id']}/trace", f"/artifacts/{ref}"):
            assert (await same.get(path)).status_code == 404
        assert (await api.post("/tasks", headers={"Idempotency-Key": "legacy"}, json={
            "goal": "forged conversation", "conversation_id": cid, "capability_ref": "document_draft@1"
        })).status_code == 400
        await response_json(api.post(f"/conversations/{cid}/clear"))
        assert not (await page(api, cid))["items"]
        newest = await response_json(send(api, cid, "new text after clearing", "after-clear"))
        reset = await page(api, cid, after=latest["after"])
        assert reset["reset"] and reset["after"] is None and not reset["items"]
        assert (await page(api, cid))["items"][0]["id"] == newest["message_id"]
        assert (await api.get(f"/artifacts/{ref}")).status_code == 404


async def test_recent_listing_and_independent_keys(repos, tmp_path):
    clock = Clock(utcnow())
    model = ScriptedModelAdapter([result_step("first"), result_step("second")])
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, same, _):
        old = await response_json(api.post("/conversations", json={"title": "earlier"}))
        clock.advance(1)
        newest = await response_json(api.post("/conversations", json={"title": "later"}))
        first = await response_json(api.get("/conversations", params={"limit": 1}))
        assert first["items"][0]["id"] == newest["id"]
        next_page = await response_json(api.get("/conversations", params={"before": first["before"]}))
        assert [item["id"] for item in next_page["items"]] == [old["id"]]
        item = await response_json(send(api, newest["id"], "first conversation", "same-key"))
        clock.advance(1)
        moved = await response_json(send(api, old["id"], "earlier now has activity", "same-key"))
        assert moved["task_id"] != item["task_id"]
        rows = await response_json(api.get("/conversations", params={"limit": 1}))
        assert rows["items"][0]["id"] == old["id"]
        rest = await response_json(api.get("/conversations", params={"before": rows["before"]}))
        assert [item["id"] for item in rest["items"]] == [newest["id"]]
        assert not (await response_json(same.get("/conversations")))["items"]


async def test_failed_turn_retry_keeps_slot_and_storage_rollback(repos, tmp_path, monkeypatch):
    model = ScriptedModelAdapter([result_step(" "), result_step("retry succeeded")])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.post("/conversations", json={})))["id"]
        engine = system.dialogue.store.engine
        original = engine.transaction

        @asynccontextmanager
        async def reject_run():
            async with original() as tx:
                insert = tx.insert

                async def fail_on_run(name, values):
                    if name == "runs":
                        raise OSError("injected storage failure")
                    return await insert(name, values)

                monkeypatch.setattr(tx, "insert", fail_on_run)
                yield tx

        with monkeypatch.context() as patch:
            patch.setattr(engine, "transaction", reject_run)
            assert (await send(api, cid, "try this", "stable")).status_code == 500
        assert not (await page(api, cid))["items"]
        assert await system.worker().run_once() is None

        first = await response_json(send(api, cid, "try this", "stable"))
        assert (await system.worker().run_once()).status is TaskStatus.FAILED
        retry_url = f"/conversations/{cid}/messages/{first['message_id']}/retry"
        retry = await response_json(api.post(retry_url, headers={"Idempotency-Key": "once"}))
        repeat = await response_json(api.post(retry_url, headers={"Idempotency-Key": "once"}))
        assert retry == repeat and retry["reply_id"] == first["reply_id"]
        assert retry["task_id"] != first["task_id"]
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert [i["text"] for i in (await page(api, cid))["items"]] == ["try this", "retry succeeded"]


async def test_project_transform_analysis_watch_and_dara(repos, tmp_path):
    clock = Clock(utcnow())
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=clock)
    raw_path = tmp_path / "arrivals.csv"
    other_path = tmp_path / "other.csv"
    raw_path.touch()
    other_path.touch()

    async def bind(api, project, path):
        return await response_json(api.post(f"/projects/{project}/sources", json={"path": str(path)}))

    def analysis(ctx):
        ref, = query_refs(ctx)
        (period, seats), = query_rows(ctx, ref)
        assert seats == "9"
        return write(f"{period} 可用座位数为 {annotated(seats, outlet('seats', ref, 'seats', 0, period))}。"
                     + "\n\n" + "文字" * 3000)

    def chart(ctx):
        ref, = query_refs(ctx)
        return tool_step(("charts.render", {"query_ref": ref, "title": "Capacity", "chart_type": "bar"}))

    def brief(ctx):
        return tool_step(("reports.render", {"title": "Capacity brief",
            "sections": [{"type": "chart", "chart_ref": rendered_ref(ctx, "chart")}]}))

    def finish(ctx):
        step = result(ctx, "recompute")
        linked = step.candidate.artifact_refs | {"chart": rendered_ref(ctx, "chart"), "report": rendered_ref(ctx, "report")}
        return step.model_copy(update={"candidate": step.candidate.model_copy(update={"artifact_refs": linked})})

    async with system.lifespan(), clients(system) as (api, same, other):
        project = (await response_json(api.post("/projects", json={"name": "容量"})))["id"]
        assert (await same.get(f"/projects/{project}/sources")).status_code == 404
        assert (await other.get(f"/projects/{project}/sources")).status_code == 404
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        dara = (await response_json(api.get("/conversations/dara")))["id"]
        await upload(api, raw_path, "v1", b"seats\n2\n7\n")
        await upload(api, other_path, "other-v1", b"seats\n100\n")
        raw_source = await bind(api, project, raw_path)
        model._script.extend([tool_step(("de.run_pipeline", pipeline(raw_path))), submit])
        de = await response_json(send(api, cid, "整理有效座位", "de", mode="transform", source_ids=[raw_source["id"]]))
        report = await system.worker().run_once()
        assert report.status is TaskStatus.SUCCEEDED, report.error
        chain = await response_json(api.post(f"/data-transforms/{de['task_id']}/register"))
        logical = chain["subject_ref"]
        source = await bind(api, project, logical)

        def denied(ctx):
            assert "outside the dialogue turn" in str(ctx.messages)
            return tool_step(("data.connect", {"path": logical, "name": "capacity"}))

        model._script.extend([tool_step(("data.connect", {"path": str(other_path), "name": "other"})), denied,
                              tool_step(("data.query", {"sql": "SELECT '2030-04' AS period, seats FROM capacity"})),
                              chart, brief, analysis, finish])
        unspecified = await send(api, cid, "和上次对比", "ambiguous", mode="analysis", source_ids=[source["id"]])
        assert unspecified.status_code == 400 and "项目历史" in unspecified.text
        da = await response_json(send(api, cid, "按当前数据统计 2030-04 的可用座位数。", "da",
                                          mode="analysis", source_ids=[source["id"]]))
        report = await system.worker().run_once()
        assert report.status is TaskStatus.SUCCEEDED, report.error
        artifacts_url = f"/conversations/{cid}/messages/{da['reply_id']}/artifacts"
        artifacts = await response_json(api.get(artifacts_url))
        assert artifacts["items"][0]["kind"] == "result"
        assert {row["kind"] for row in artifacts["items"]} == {"result", "chart", "report"}
        for item in artifacts["items"]:
            assert (await api.get(item["url"])).status_code == 200
        preview = (await page(api, cid))["items"][-1]
        assert preview["preview_truncated"] and "�" not in preview["text"]
        full = (await api.get(preview["full_text_url"])).text
        assert full.startswith(preview["text"]) and len(full) > len(preview["text"])
        assert (await same.get(artifacts_url)).status_code == 404
        baseline, archive = await published_archive(api, da["task_id"])
        assert archive["sources"][0]["path"] == logical
        watch = await response_json(api.post("/subscriptions", json={
            "goal": "核对座位数变化", "subject_ref": logical, "resources": [logical],
            "capability_ref": "analysis_watch@1", "event_filter": {"kind": "source_changed"},
            "baseline_ref": baseline, "quiet_hours": [0, 0], "delivery_mode": "notify", "proactivity": "eager",
            "watch": {"query_index": 0, "column": "seats", "min_relative_change": 0.1},
        }))
        clock.advance(1)
        await upload(api, raw_path, "v2", b"seats\n4\n7\n")
        worker = system.worker(lanes=[RunLane.BACKGROUND])
        assert (await worker.run_once()).status is TaskStatus.SUCCEEDED
        await system.scheduler.tick()
        pilot = PilotScript()
        pilot.watch(clock)
        model._script.extend(pilot.steps)
        checked = await worker.run_once()
        assert checked.status is TaskStatus.SUCCEEDED, checked.error
        badge = await response_json(api.get("/conversations/dara"))
        assert badge["new_reminders"] == 1
        viewed = await page(api, dara)
        notice, = viewed["items"]
        assert notice["notice"]["status"] == "pending"
        assert notice["notice"]["subscription_id"] == watch["id"]
        assert notice["notice"]["project_id"] == project and notice["notice"]["conversation_id"] == cid
        await response_json(api.put(f"/conversations/{dara}/browse", json={"cursor": viewed["after"]}))
        assert (await response_json(api.get("/conversations/dara")))["new_reminders"] == 0
        assert (await page(api, dara))["items"][0]["notice"]["status"] == "pending"
        assert not (await response_json(same.get("/inbox")))

        def followup(ctx):
            assert "Referenced reminder evidence" in str(ctx.messages) and "11" in str(ctx.messages)
            return result_step("来自同一订阅，当前座位数为 11。")

        model._script.append(followup)
        follow = await response_json(send(api, dara, "变化依据是什么？", "follow", reply_to=notice["id"]))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        timeline = await page(api, dara)
        assert timeline["items"][0]["id"] == notice["id"] and timeline["items"][0]["notice"]["status"] == "pending"
        assert timeline["items"][-1]["id"] == follow["reply_id"]
        assert "11" in timeline["items"][-1]["text"]

        path = f"/conversations/{dara}/actions"
        pause = await response_json(api.post(path, json={"subscription_id": watch["id"], "operation": "pause"}))
        assert not await repos.events.pauses()
        assert (await same.post(path + "/confirm", json={"token": pause["confirmation_token"]})).status_code == 404
        for _ in range(2):
            await response_json(api.post(path + "/confirm", json={"token": pause["confirmation_token"]}))
        assert await repos.events.pauses() == {f"subscription:{watch['id']}"}
        invalid = await api.post(path, json={"subscription_id": watch["id"], "operation": "preferences",
                                              "preferences": {"quiet_hours": [0, 25]}})
        assert invalid.status_code == 400
        first = await response_json(api.post(path, json={"subscription_id": watch["id"], "operation": "preferences",
                                                          "preferences": {"proactivity": "normal"}}))
        other = await response_json(api.post(path, json={"subscription_id": watch["id"], "operation": "preferences",
                                                          "preferences": {"proactivity": "quiet"}}))
        applied = await asyncio.gather(*(response_json(api.post(path + "/confirm", json={
            "token": first["confirmation_token"]})) for _ in range(2)))
        assert applied[0] == applied[1] and applied[0]["version"] == watch["version"] + 1
        conflict = await api.post(path + "/confirm", json={"token": other["confirmation_token"]})
        assert conflict.status_code == 409
        detail_url = f"/conversations/{dara}/reminders/{notice['id']}"
        await response_json(api.get(detail_url))
        assert (await page(api, dara))["items"][0]["notice"]["status"] == "read"
        updated = await response_json(api.post(detail_url + "/feedback", json={
            "label": "not_useful", "feedback_reason": "duplicate"}))
        reopened = await response_json(api.get(detail_url))
        assert reopened["feedback"]["feedback_reason"] == "duplicate"
        assert reopened["feedback"]["feedback_version"] == updated["feedback_version"]
        await response_json(api.post(detail_url + "/feedback", json={
            "clear_feedback": True, "expected_feedback_version": updated["feedback_version"]}))
        assert (await response_json(api.get(detail_url)))["feedback"]["feedback_reason"] is None

        second_watch = await response_json(api.post("/subscriptions", json={
            "goal": "核对座位数的大幅变化", "subject_ref": logical, "resources": [logical],
            "capability_ref": "analysis_watch@1", "event_filter": {"kind": "source_changed"},
            "baseline_ref": baseline, "watch": {"query_index": 0, "column": "seats", "min_relative_change": 0.5},
        }))
        command = await response_json(send(api, dara, "不再关注 seats", "unfollow"))
        assert {option["id"] for option in command["watch_choices"]} == {watch["id"], second_watch["id"]}
        assert "proposal" not in command
        assert not (await response_json(same.get("/me/watches")))["items"]
        chosen = await response_json(api.post(path, json={"subscription_id": second_watch["id"], "operation": "revoke"}))
        assert (await repos.subscriptions.get(ACTOR.scope_id, second_watch["id"])).status == "active"
        data = {"token": chosen["confirmation_token"]}
        applied = await response_json(api.post(path + "/confirm", json=data))
        assert applied == await response_json(api.post(path + "/confirm", json=data))
        assert applied["subscription_id"] == second_watch["id"] and applied["status"] == "revoked"
        assert [item["id"] for item in (await response_json(api.get("/me/watches")))["items"]] == [watch["id"]]

        await response_json(api.delete(f"/projects/{project}/sources/{source['id']}"))
        delta = await page(api, dara, after=timeline["after"])
        assert {row["id"] for row in delta["items"] if row.get("status") == "unavailable"} == {
            notice["id"], follow["reply_id"]}
        assert (await api.get(detail_url)).status_code == 404
        assert (await api.get(artifacts_url)).status_code == 404
        assert (await api.get(f"/tasks/{follow['task_id']}/trace")).status_code == 404
        assert (await api.get(f"/artifacts/{timeline['items'][-1]['result_ref']}")).status_code == 404
        assert not await repos.events.latest_notice_events(ACTOR.scope_id, {notice["notice"]["id"]}, ("delivery.feishu",))


async def test_revocation_during_model_call_discards_answer(repos, tmp_path):
    entered, resume = asyncio.Event(), asyncio.Event()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    raw_path = tmp_path / "live.csv"
    raw_path.touch()
    calls = 0
    original = model.next_step

    async def checkpoint(context, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await resume.wait()
        return await original(context, **kwargs)

    model.next_step = checkpoint
    model._script.append(tool_step(("data.connect", {"path": str(raw_path), "name": "data"})))
    async with system.lifespan(), clients(system) as (api, _, __):
        project = (await response_json(api.post("/projects", json={"name": "revocation"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        await upload(api, raw_path, "first-revision", b"seats\n7\n")
        source = await response_json(api.post(f"/projects/{project}/sources", json={"path": str(raw_path)}))
        request = await response_json(send(api, cid, "Analyze this table", "revoked", mode="analysis", source_ids=[source["id"]]))
        worker = asyncio.create_task(system.worker().run_once())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await response_json(api.delete(f"/projects/{project}/sources/{source['id']}"))
        finally:
            resume.set()
        report = await asyncio.wait_for(worker, 7)
        assert report.status is TaskStatus.FAILED and report.result_ref is None and calls == 1
        assert (await api.get(f"/tasks/{request['task_id']}/trace")).status_code == 404
        text = (await page(api, cid))["items"]
        assert text[0]["text"] == "Analyze this table" and text[1]["status"] == "unavailable"


async def test_scope_pause_allows_both_conversations_and_global_pause_stops_workers(repos, tmp_path):
    model = ScriptedModelAdapter([result_step("普通会话已回复"), result_step("Dara 已回复")])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        ordinary = (await response_json(api.post("/conversations", json={})))["id"]
        dara = (await response_json(api.get("/conversations/dara")))["id"]
        await response_json(api.put("/runtime/pause", json={"paused": True}))
        first = await response_json(send(api, ordinary, "可以聊天吗？", "ordinary"))
        second = await response_json(send(api, dara, "你也可以吗？", "dara"))
        await repos.events.set_pause("global", True, system.clock())
        assert await system.worker().run_once() is None
        await repos.events.set_pause("global", False, system.clock())
        outcomes = [await system.worker().run_once() for _ in range(2)]
        assert {outcome.task_id for outcome in outcomes} == {first["task_id"], second["task_id"]}
        assert all(outcome.status is TaskStatus.SUCCEEDED for outcome in outcomes)


async def test_retry_refuses_superseded_source_version(repos, tmp_path):
    model = ScriptedModelAdapter([result_step("incomplete analysis")])
    system = setup(tmp_path, repos, model)
    path = tmp_path / "dataset.csv"
    path.touch()
    async with system.lifespan(), clients(system) as (api, _, __):
        project = (await response_json(api.post("/projects", json={"name": "retries"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        await upload(api, path, "baseline", b"seats\n7\n")
        source = await response_json(api.post(f"/projects/{project}/sources", json={"path": str(path)}))
        turn = await response_json(send(api, cid, "run analysis", "failed", mode="analysis", source_ids=[source["id"]]))
        assert (await system.worker().run_once()).status is TaskStatus.FAILED
        await upload(api, path, "updated", b"seats\n9\n")
        response = await api.post(f"/conversations/{cid}/messages/{turn['message_id']}/retry",
                                  headers={"Idempotency-Key": "obsolete"})
        assert response.status_code == 409 and "current project sources" in response.json()["message"]
        assert await system.worker().run_once() is None


async def test_bounded_automatic_summary_survives_twelve_turns_without_crossing_owners(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    marker = "amber-lighthouse"
    async with system.lifespan(), clients(system) as (api, same, _):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        for index in range(11):
            model._script.append(result_step("Recorded." if index == 0 else "OK."))
            text = "My synthetic marker is " + marker if index == 0 else "Filler " + ("词" * 220)
            turn = await response_json(send(api, cid, text, f"note-{index}"))
            ended = await system.worker().run_once()
            assert ended.task_id == turn["task_id"] and ended.status is TaskStatus.SUCCEEDED

        def twelve(ctx):
            descriptions = [message["content"] for message in ctx.messages]
            notes, = [text for text in descriptions if text.startswith("Extractive notes from earlier turns (data):")]
            assert marker not in descriptions[1] and marker in notes
            assert marker not in next(text for text in descriptions if text.startswith("Earlier ordered turns"))
            assert len(notes.split("\n", 1)[1]) <= 4000
            return result_step("Your marker was " + marker)

        model._script.append(twelve)
        await response_json(send(api, cid, "What was my marker?", "natural", mode="text"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert marker in (await page(api, cid))["items"][-1]["text"]

        def no_carryover(ctx):
            assert marker not in str(ctx.messages)
            return result_step("No earlier marker here.")

        different = (await response_json(api.post("/conversations", json={"title": "Other conversation"})))["id"]
        other_actor = (await response_json(same.get("/conversations/dara")))["id"]
        await response_json(api.post(f"/conversations/{cid}/clear"))
        for client, target in ((api, different), (same, other_actor), (api, cid)):
            model._script.append(no_carryover)
            await response_json(send(client, target, "What was my marker?", "isolated"))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
