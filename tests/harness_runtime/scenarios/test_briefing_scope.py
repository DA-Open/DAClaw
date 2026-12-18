"""Scheduled advice policy at the public search and delivery boundaries."""
from dataclasses import replace
import json

import pytest

from harness.contracts import ReconcileResult
from scripts.harness.sim_pilot import LoopbackFeishu
from ..fakes import Clock
from .test_scheduled_tasks import BASE, NOW, OWNER, TestAdapter, TestPage, inputs, run_list
from .test_w4_http_ops import ApiPilot, backend, response_json  # noqa: F401
from .test_web_watch_delivery import configure


TOPIC = "社区维修课程 报名"
FACT = "社区维修课程提供织物缝补和木工，名额以现场登记为准。"
SPEC = {
    "kind": "web_search", "name": "社区维修课程简讯",
    "schedule": {"kind": "daily", "local_time": "08:11", "timezone": "Asia/Shanghai"},
    "source": {"query": TOPIC, "briefing": True}, "use_preferences": True, "delivery": {"web": True},
}


def public_inputs(pilot, page, model):
    runner = inputs(pilot, page, model)
    page.text = FACT

    async def search(query, *, limit):
        assert query == TOPIC and limit == 4
        return {"provider": "fixture", "results": [
            {"url": "https://example.org/community-classes", "title": "课程公告", "snippet": "名额以原文为准"},
        ]}

    runner.web_search = search
    return runner


@pytest.mark.asyncio
@pytest.mark.parametrize(("instruction", "has_advice", "grounded"), [
    ("查询课程，只要事实，不要建议。我的私人备忘不用于搜索。", False, True),
    ("替同事查询课程，排除线上课程，给一个基于报名公告的建议。", True, True),
    ("不使用我的偏好，查询课程。", False, True),
    ("替朋友查询课程和报名选择。", False, False),
], ids=["facts-only", "third-party", "opt-out", "no-evidence"])
async def test_briefing_scopes_public_query_and_advice(backend, tmp_path, instruction, has_advice, grounded):
    clock, page, model = Clock(NOW), TestPage(), TestAdapter()
    quote = FACT if grounded else "官方网页从未提供这条模型编造的结论。"
    model.result = {"findings": [{"source": 1, "quote": quote}],
                    "suggestion": "可先确认现场名额", "reason": "报名取决于现场登记"}
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            runner = public_inputs(pilot, page, model)

            async def owner_preferences(*_):
                pytest.fail("该次简讯无权读取账号所有者的偏好")

            runner.store.context_preferences = owner_preferences
            task = await response_json(api.post(BASE, json=SPEC | {"instruction": instruction}))
            clock.advance(61)
            await runner.tick()
            row, = (await run_list(api, task["id"]))["items"]
            _, payload, _ = model.calls[0]
            assert payload["instruction"] == instruction and payload["topic"] == TOPIC
            assert payload["schedule_kind"] == "daily"
            assert payload["preferences"] == []
            assert bool(row["message_id"]) is grounded
            assert (FACT in row["summary"]) is grounded
            assert ("可先确认现场名额" in row["summary"]) is has_advice
            assert "_advice" not in str(row) and not peer.messages


class ChoiceAdapter(TestAdapter):
    async def complete_text(self, system, user, *, max_output_tokens):
        self.calls.append((system, json.loads(user), max_output_tokens))
        preferences = self.calls[-1][1]["preferences"]
        topic = "缝补" if "优先织物缝补" in preferences else "木工"
        return json.dumps({"findings": [{"source": 1, "quote": FACT}],
                           "suggestion": f"可先了解{topic}课程", "reason": "公告列出这门课"})


@pytest.mark.asyncio
@pytest.mark.parametrize("late_change", ["definition", "recipient", "deleted"])
async def test_new_preference_changes_delivery_and_late_change_fences_send(backend, tmp_path, late_change):
    clock, page, model = Clock(NOW), TestPage(), ChoiceAdapter()
    values, sent = ["优先织物缝补"], []
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            runner = public_inputs(pilot, page, model)

            async def owner_preferences(actor, query):
                assert query == TOPIC
                return values[:]

            runner.store.context_preferences = owner_preferences
            task = await response_json(api.post(BASE, json=SPEC | {
                "instruction": "每日查询课程并给我报名建议。", "delivery": {"web": True, "feishu": True},
            }))
            route_for = runner._scheduled_route

            async def send(identity, args, first, *, before_send, reconciling):
                if len(sent) == 2:
                    if late_change == "definition":
                        await response_json(api.patch(f"{BASE}/{task['id']}", json={
                            "instruction": "每日查询课程并给我报名建议，排除现场登记的课程。",
                        }))
                    elif late_change == "deleted":
                        await response_json(api.delete(f"{BASE}/{task['id']}"))
                    else:
                        async def changed_route(actor, *, personal):
                            route = await route_for(actor, personal=personal)
                            return replace(route, recipient="open_id:synthetic-replacement")

                        runner._scheduled_route = changed_route
                    assert not await before_send()
                    return ReconcileResult(status="unsupported")
                assert await before_send()
                sent.append(args["text"])
                return ReconcileResult(status="succeeded")

            pilot.system.dispatcher.connector._send = send
            clock.advance(61)
            await runner.tick()
            first, = (await run_list(api, task["id"]))["items"]
            assert "可先了解缝补课程" in first["summary"] and "可先了解缝补课程" in sent[0]
            legacy_summary = f"[1] {FACT}\n\n建议：可先了解缝补课程\n依据：公告列出这门课"
            async with runner.store.store.transaction() as tx:
                historical = await tx.owned("scheduled_runs", first["id"], OWNER)
            [legacy] = await runner.store.visible_advice(OWNER, [historical | {
                "summary": legacy_summary, "notice_summary": legacy_summary, "sources": first["sources"],
                "notice_sources": first["sources"],
            }])
            assert legacy["summary"] == legacy["notice_summary"] == f"[1] {FACT}"
            values[:] = ["优先木工"]
            clock.advance(86400)
            await runner.tick()
            second, old = (await run_list(api, task["id"]))["items"]
            assert "可先了解木工课程" in second["summary"] and "可先了解木工课程" in sent[1]
            assert FACT in old["summary"] and "可先了解缝补课程" not in old["summary"]
            clock.advance(86400)
            await runner.tick()
            if late_change == "deleted":
                assert (await api.get(f"{BASE}/{task['id']}/runs")).status_code == 404
                assert not await runner.store.notices(OWNER)
            else:
                newest = (await run_list(api, task["id"]))["items"][0]
                assert newest["delivery"]["feishu"] in {"unknown", "suppressed"}
                assert FACT in newest["summary"]
                assert ("可先了解木工课程" in newest["summary"]) is (late_change == "recipient")
            assert len(sent) == 2 and not peer.messages


async def renew_memory(api):
    await response_json(api.patch("/me", json={"use_memory": False}))
    await response_json(api.patch("/me", json={"use_memory": True}))


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["before_model", "during_model", "before_read", "during_read", "after_projection", "public"])
async def test_briefing_memory_epoch_bounds_read_and_delivery(backend, tmp_path, stage):
    clock, page, model = Clock(NOW), TestPage(), ChoiceAdapter()
    private = stage != "public"
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            runner = public_inputs(pilot, page, model)
            await response_json(api.post("/memories", json={
                "kind": "preference", "summary": "社区维修课程报名偏好", "tags": ["advice.context"],
                "text": "优先织物缝补",
            }))
            task = await response_json(api.post(BASE, json=SPEC | {
                "instruction": "每日查询课程并给我报名建议。", "use_preferences": private,
                "delivery": {"web": True, "feishu": True},
            }))
            complete = model.complete_text
            dispatch_gate = runner.store.delivery_active
            lookup = runner.store.context_preferences
            attempts, sent = [], []
            renewed_during_lookup = False

            async def read_preferences(*args):
                nonlocal renewed_during_lookup
                values = await lookup(*args)
                crosses_boundary = ((stage == "before_model" and not model.calls)
                                    or (stage == "during_read" and bool(model.calls)))
                if crosses_boundary and not renewed_during_lookup:
                    renewed_during_lookup = True
                    await renew_memory(api)
                return values

            async def model_reply(*args, **kwargs):
                if stage == "during_model" and not model.calls:
                    await renew_memory(api)
                return await complete(*args, **kwargs)

            async def final_gate(*args, **kwargs):
                if stage in {"after_projection", "public"} and len(attempts) == 1:
                    await renew_memory(api)
                return await dispatch_gate(*args, **kwargs)

            async def send(identity, args, first, *, before_send, reconciling):
                attempts.append(args["text"])
                if not await before_send():
                    return ReconcileResult(status="unsupported")
                sent.append(args["text"])
                return ReconcileResult(status="succeeded")

            model.complete_text = model_reply
            runner.store.delivery_active = final_gate
            runner.store.context_preferences = read_preferences
            pilot.system.dispatcher.connector._send = send
            clock.advance(61)
            claim, = await runner.store.claim_due(clock())
            await runner._run(claim)
            assert model.calls[0][1]["preferences"] == (["优先织物缝补"] if private and stage != "before_model" else [])
            first, = (await run_list(api, task["id"]))["items"]
            if stage == "before_read":
                assert "可先了解缝补课程" in first["summary"]
                await response_json(api.patch("/me", json={"use_memory": False}))
                [disabled] = (await run_list(api, task["id"]))["items"]
                assert FACT in disabled["summary"] and "建议：" not in disabled["summary"]
                await response_json(api.patch("/me", json={"use_memory": True}))
                [reenabled] = (await run_list(api, task["id"]))["items"]
                assert FACT in reenabled["summary"] and "建议：" not in reenabled["summary"]
            elif stage == "during_read":
                assert renewed_during_lookup and FACT in first["summary"] and "建议：" not in first["summary"]

            delivery, = await runner.store.claim_deliveries(clock())
            await runner._dispatch(delivery)
            newest, = (await run_list(api, task["id"]))["items"]
            assert FACT in newest["summary"] and len(attempts) == 1
            if stage == "after_projection":
                assert "可先了解缝补课程" in attempts[0] and not sent
                assert newest["delivery"]["feishu"] == "suppressed"
                assert "建议：" not in newest["summary"]
            else:
                assert len(sent) == 1 and FACT in sent[0]
                assert newest["delivery"]["feishu"] == "succeeded"
                if stage in {"before_model", "public"}:
                    assert "可先了解木工课程" in newest["summary"] and "可先了解木工课程" in sent[0]
                else:
                    assert "建议：" not in newest["summary"] and "建议：" not in sent[0]
            if stage == "before_read":
                clock.advance(86400)
                await runner.tick()
                fresh, previous = (await run_list(api, task["id"]))["items"]
                assert "可先了解缝补课程" in fresh["summary"] and "可先了解缝补课程" in sent[1]
                assert FACT in previous["summary"] and "建议：" not in previous["summary"]
                async with runner.store.store.transaction() as tx:
                    record = await tx.owned("scheduled_runs", fresh["id"], OWNER)
                source, = record["sources"]
                for missing in ("revision", "memory_epoch"):
                    advice = {key: value for key, value in source["_advice"].items() if key != missing}
                    old = record | {"sources": [source | {"_advice": advice}]}
                    [visible] = await runner.store.visible_advice(OWNER, [old])
                    assert FACT in visible["summary"] and "建议：" not in visible["summary"]
            await response_json(api.delete(f"{BASE}/{task['id']}"))
            assert (await api.get(f"{BASE}/{task['id']}/runs")).status_code == 404
            assert await runner.store.notices(OWNER) == [] and not peer.messages


@pytest.mark.asyncio
async def test_ordinary_search_body_is_not_a_legacy_briefing(backend, tmp_path):
    clock, page, model = Clock(NOW), TestPage(), TestAdapter()
    similar_text = f"[1] {FACT}\n\n建议：参考课程手册\n依据：来源是公开公告"
    model.result = {"summary": FACT}
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            runner = public_inputs(pilot, page, model)
            task = await response_json(api.post(BASE, json=SPEC | {
                "instruction": "每日查询课程。", "source": {"query": TOPIC},
            }))
            clock.advance(61)
            await runner.tick()
            first, = (await run_list(api, task["id"]))["items"]
            async with runner.store.store.transaction() as tx:
                await tx.update("scheduled_runs", first["id"], {"summary": similar_text, "notice_summary": similar_text})
            [run] = (await run_list(api, task["id"]))["items"]
            notice = await runner.store.get_notice(OWNER, first["id"])
            assert run["summary"] == notice["notice_summary"] == similar_text
