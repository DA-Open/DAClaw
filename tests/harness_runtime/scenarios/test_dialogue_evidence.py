"""Normal HTTP and worker regression for anchored dialogue and authoritative reads."""
import json

import pytest

from harness.contracts import MemoryKind, MemoryStatus, TaskStatus, canonical_json
from harness.dialogue_context import RECENT_BYTES
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, context_part, page, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio
_ORIGINAL_DETAIL = "rack-68342"
_FACT_DETAIL = "bench-52965"
_CANDIDATE_DETAIL = "candidate-09871"


async def test_public_web_search_authorizes_own_result_and_rejects_unreturned_links(repos, tmp_path, monkeypatch):
    from harness.personal.web_page import PageSnapshot
    from harness.tools.connectors import dialogue_evidence

    requested = "城市自行车链条维护"
    source = "https://example.org/bicycle"
    foreign = "https://different.example.org/another"
    calls = []

    async def search(keywords):
        calls.append(("search", keywords))
        return {"provider": "test", "results": [{"url": source, "title": "维护手册", "snippet": "索引摘要"}]}

    async def read(url):
        calls.append(("read", url))
        return PageSnapshot("维护手册", "清洁后应彻底擦干。", "synthetic")

    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    monkeypatch.setattr(dialogue_evidence, "read_public_page", read)
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        model._script.extend([
            tool_step(("public.search_web", {"query": requested})),
            tool_step(("public.read_page", {"url": foreign})),
            tool_step(("public.read_page", {"url": source})),
            lambda ctx: result_step("清洁后应擦干。[维护手册](" + source + ")")
                if "清洁后应彻底擦干" in str(ctx.messages) else result_step("未读取"),
        ])
        sent = await response_json(send(api, cid, "查一下" + requested, "web-search"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert calls == [("search", requested), ("read", source)]
        assert source in (await page(api, cid, around=sent["reply_id"]))["items"][-1]["text"]

        # Selecting the public search skill also authorizes a bare topic, but
        # never a word sourced from another turn or from memory.
        model._script.extend([
            tool_step(("public.search_web", {"query": "会话中的私有主题"})),
            tool_step(("public.search_web", {"query": requested})),
            result_step("另一次搜索已完成。"),
        ])
        await response_json(api.post(f"/conversations/{cid}/messages",
            headers={"Idempotency-Key": "search-skill"}, json={"text": requested, "skills": ["web_search"]}))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert calls[-1] == ("search", requested) and len(calls) == 3

        public_question = "上海博物馆东馆这周的开放时间有变化吗？"
        topic = "上海博物馆东馆 开放时间"
        model._script.extend([tool_step(("public.search_web", {"query": topic})), result_step("已查公开来源。")])
        await response_json(send(api, cid, public_question, "natural-current"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert calls[-1] == ("search", topic)

        model._script.extend([tool_step(("public.search_web", {"query": "这周的开放时间"})), result_step("留在会话内。")])
        await response_json(send(api, cid, "我附件里的会所这周的开放时间有变化吗？", "private-current"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert len(calls) == 4


async def test_old_anchor_and_reread_use_actual_owned_original(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        submissions = []
        for i in range(12):
            text = "校验台样机的归档记录" if i == 0 else f"独立的合成回合 {i}"
            submissions.append(await response_json(send(api, cid, text, f"archive-{i}")))
            model._script.append(result_step(
                "归档说明。" + "补充背景。" * 65 + " 实际存放 " + _ORIGINAL_DETAIL if i == 0 else f"合成回复 {i}"
            ))
            assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        first = submissions[0]
        first_ref = f"turn:{first['message_id'].split(':')[0]}@{first['task_id']}"
        middle = submissions[4]["reply_id"]
        current = await page(api, cid, limit=3)
        assert middle not in [row["id"] for row in current["items"]]
        older = await page(api, cid, around=middle, limit=3)
        assert older["anchor_id"] == middle
        assert [row["id"] for row in older["items"][1::2]] == [
            submissions[i]["reply_id"] for i in (3, 4, 5)
        ]
        before = await page(api, cid, before=older["before"], limit=2)
        assert [row["id"] for row in before["items"][1::2]] == [submissions[i]["reply_id"] for i in (1, 2)]
        assert (await peer.get(f"/conversations/{cid}/messages", params={"around": middle})).status_code == 404

        def locate(ctx):
            assert "dialogue.search_history" in {tool.name for tool in ctx.tool_specs}
            assert _ORIGINAL_DETAIL not in str(ctx.messages)
            assert context_part(ctx)["history_candidates"][0]["ref"] == first_ref
            assert context_part(ctx, manifest=True)["history_candidates"][0]["ref"] == first_ref
            return tool_step(("dialogue.search_history", {"query": "校验台"}))

        def read(ctx):
            assert first_ref in str(ctx.messages)
            assert _ORIGINAL_DETAIL not in str(ctx.messages)
            return tool_step(("dialogue.read_history", {"ref": first_ref}))

        def answer(ctx):
            assert _ORIGINAL_DETAIL in str(ctx.messages)
            assert "/chat/dara?message=" + first["reply_id"] in str(ctx.messages)
            return result_step(_ORIGINAL_DETAIL)

        model._script.extend([locate, read, answer])
        queried = await response_json(send(api, cid, "校验台样机究竟在哪个架位？", "verify-archive"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert (await page(api, cid, around=queried["reply_id"], limit=1))["items"][-1]["text"] == _ORIGINAL_DETAIL
        actions = await system.repos.actions.list_for_task(queried["task_id"])
        assert {action.tool for action in actions if action.status.value == "succeeded"} == {
            "dialogue.search_history", "dialogue.read_history",
        }

        ordinary = (await response_json(api.post("/conversations", json={"title": "另一个会话"})))["id"]
        assert (await api.get(f"/conversations/{ordinary}/messages", params={"around": first["reply_id"]})).status_code == 404

        def unauthorized(ctx):
            assert "原文已清除、版本已更新或无权读取" in str(ctx.messages)
            assert _ORIGINAL_DETAIL not in str(ctx.messages)
            return result_step("无权读取")

        model._script.extend([tool_step(("dialogue.read_history", {"ref": first_ref})), unauthorized])
        await response_json(send(api, ordinary, "另一个会话不能读取这条消息", "foreign-archive"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        await response_json(api.post(f"/conversations/{cid}/clear"))
        assert (await api.get(f"/conversations/{cid}/messages", params={"around": first["reply_id"]})).status_code == 404
        assert not (await response_json(api.get(f"/conversations/{cid}/search", params={"q": "校验台"})))["items"]
        assert (await send(api, cid, "引用旧内容", "cleared-parent", reply_to=first["reply_id"])).status_code == 404
        model._script.extend([tool_step(("dialogue.read_history", {"ref": first_ref})), unauthorized])
        await response_json(send(api, cid, "清除后的会话不能读取这条消息", "cleared-archive"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED


async def test_fact_catalog_requires_current_versioned_read_and_drops_revoked_cache(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        first_dara = (await response_json(api.get("/conversations/dara")))["id"]
        peer_dara = (await response_json(peer.get("/conversations/dara")))["id"]
        fact = await response_json(api.post("/memories", json={
            "kind": "fact", "text": "实际编号 " + _FACT_DETAIL, "summary": "计划会议实验台编号", "tags": ["实验台"],
        }))
        await response_json(api.post("/memories", json={
            "kind": "fact", "text": _CANDIDATE_DETAIL, "summary": "尚待确认实验台", "status": "candidate",
        }))
        ref = f"memory:{fact['id']}@{fact['version']}"
        episode = await system.memory.remember(ACTOR.scope_id, ACTOR.actor_id, MemoryKind.EPISODE, "episode-96815",
            status=MemoryStatus.CONFIRMED, summary="某次巡检的实验台经过", tags=["实验台"],
            source_ref=f"user:{ACTOR.actor_id}", subject_ref=None, expires_at=None)
        episode_ref = f"memory:{episode.id}@{episode.version}"

        def found(ctx):
            data = str(ctx.messages)
            assert ref in data and _FACT_DETAIL not in data and _CANDIDATE_DETAIL not in data and episode_ref not in data
            return tool_step(("dialogue.read_fact", {"ref": ref}))

        def confirmed(ctx):
            assert _FACT_DETAIL in str(ctx.messages) and "confirmed_fact" in str(ctx.messages)
            return result_step(_FACT_DETAIL)

        model._script.extend([tool_step(("dialogue.search_facts", {"query": "实验台"})), found, confirmed])
        item = await response_json(send(api, first_dara, "实验台的确切编号？", "fact-first"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert (await page(api, first_dara, around=item["reply_id"], limit=1))["items"][-1]["text"] == _FACT_DETAIL

        def blocked(ctx):
            data = str(ctx.messages)
            assert "原文已清除、版本已更新或无权读取" in data and _FACT_DETAIL not in data
            assert "episode-96815" not in data
            return result_step("无权读取")

        model._script.extend([tool_step(("dialogue.read_fact", {"ref": ref})), blocked])
        await response_json(send(peer, peer_dara, "读取另一账号的事实", "fact-peer"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        model._script.extend([tool_step(("dialogue.read_fact", {"ref": episode_ref})), blocked])
        await response_json(send(api, first_dara, "尝试把巡检经过当作事实", "episode-blocked"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        await response_json(api.post(f"/memories/{fact['id']}/forget"))
        assert (await api.get(f"/conversations/{first_dara}/messages", params={"around": item["reply_id"]})).status_code == 404
        model._script.extend([tool_step(("dialogue.read_fact", {"ref": ref})), blocked])
        await response_json(send(api, first_dara, "查询撤回前的实验台详情", "fact-revoked"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED


async def test_dara_public_search_uses_current_query_and_returns_real_joined_tool_result(repos, tmp_path, monkeypatch):
    from harness.personal import public_search

    calls = []

    async def substitute(query, *, lookback_days, limit):
        calls.append((query, lookback_days, limit))
        return [{"id": "arxiv:2501.00001", "title": "合成论文", "url": "https://arxiv.org/abs/2501.00001",
                 "published": "2025-01-04", "summary": "测试夹具"}]

    monkeypatch.setattr(public_search, "search_public", substitute)
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, _):
        cid = (await response_json(api.get("/conversations/dara")))["id"]

        def search(ctx):
            assert "public.search_papers" in {tool.name for tool in ctx.tool_specs}
            return tool_step(("public.search_papers", {"query": "context retrieval", "lookback_days": 7}))

        def respond(ctx):
            assert "https://arxiv.org/abs/2501.00001" in str(ctx.messages)
            return result_step("找到 [合成论文](https://arxiv.org/abs/2501.00001)。")

        model._script.extend([search, respond])
        item = await response_json(send(api, cid, "联网查找 context retrieval 的论文", "public-one"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert calls == [("context retrieval", 7, 5)]
        assert "arxiv.org" in (await page(api, cid, around=item["reply_id"], limit=1))["items"][-1]["text"]

        def plain(ctx):
            assert "请先在当前消息中提出搜索或读取公开网页" in str(ctx.messages)
            return result_step("按当前会话查询。")

        model._script.extend([tool_step(("public.search_papers", {"query": "context retrieval"})), plain])
        await response_json(send(api, cid, "搜一下我以前的消息", "public-two"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert len(calls) == 1


async def test_scheduled_anchor_survives_reopen_but_never_resurrects_cleared_notice(repos, tmp_path):
    from harness.storage.scheduled_tasks import TaskSpec

    clock = Clock()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, peer, _):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        scheduled = system.scheduled_tasks
        rule = await scheduled.create(ACTOR, TaskSpec.model_validate({
            "name": "公开公告", "instruction": "检查公开公告正文", "kind": "web_change",
            "source": {"url": "https://example.org/announcements"},
            "schedule": {"kind": "interval", "timezone": "UTC", "interval_minutes": 15},
        }), clock())

        async def publish(summary):
            clock.advance(900)
            claim, = await scheduled.claim_due(clock())
            assert await scheduled.complete(claim, clock(), status="changed", summary=summary)
            runs = await scheduled.runs(ACTOR, rule["id"])
            return runs["items"][0]["message_id"]

        old = await publish("清除前尚未打开的公告")
        assert old.startswith("scheduledrun_") and await system.dialogue.store.lookup("entries", old) is None
        await response_json(api.post(f"/conversations/{cid}/clear"))
        assert (await api.get(f"/conversations/{cid}/messages", params={"around": old})).status_code == 404
        new = await publish("清除后新公告的合成详情 43567")
        anchor = await page(api, cid, around=new, limit=1)
        assert len(anchor["items"]) == 1 and anchor["anchor_id"] == new
        assert anchor["items"][0]["notice"]["summary"] == "清除后新公告的合成详情 43567"
        assert await system.dialogue.store.unseen(ACTOR, cid) == 1
        assert (await peer.get(f"/conversations/{cid}/messages", params={"around": new})).status_code == 404
        assert [row["id"] for row in (await page(api, cid))["items"]] == [new]

        def followup(ctx):
            reference, = context_part(ctx)["references"]
            assert reference["type"] == "reminder"
            assert "合成详情 43567" in str(ctx.messages)
            return result_step("已核对编号 43567")

        model._script.append(followup)
        await response_json(send(api, cid, "这条公告的编号？", "scheduled-ref", reply_to=new))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        await scheduled.delete(ACTOR, rule["id"], clock())
        assert (await api.get(f"/conversations/{cid}/messages", params={"around": new})).status_code == 404


async def test_preference_uses_confirmed_version_and_bounded_original(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        peer_cid = (await response_json(peer.get("/conversations/dara")))["id"]
        initial = await response_json(api.post("/memories", json={
            "kind": "preference", "summary": "整理风格候选", "text": "等待确认的格式长记忆",
            "status": "candidate",
        }))

        def see_reference(ref=None, text=None):
            def reply(ctx):
                supplied = context_part(ctx)["preferences"]
                assert bool(supplied) == (ref is not None)
                assert "等待确认的格式长记忆" not in str(supplied)
                if ref:
                    assert supplied[0]["ref"] == ref and text in supplied[0]["text"]
                    assert "本月月底前不要使用表格。" in supplied[0]["text"]
                    assert supplied[0]["text"].count("补充描述。") == 1
                return result_step("确认使用当前设置")
            return reply

        async def answer(client, convo, key, inspect):
            model._script.append(inspect)
            await response_json(send(client, convo, "请提供合成演示", key))
            assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED

        await answer(api, cid, "no-candidate", see_reference())
        edited = await response_json(api.post(f"/memories/{initial['id']}/revise", json={
            "summary": "经过编辑的整理风格", "text": "先列步骤，再补充说明。" + "补充描述。" * 150 + "本月月底前不要使用表格。",
            "tags": [],
        }))
        await answer(api, cid, "candidate-stays-out", see_reference())
        confirmed = await response_json(api.post(f"/memories/{edited['id']}/confirm"))
        ref = f"memory:{confirmed['id']}@{confirmed['version']}"
        await answer(api, cid, "has-confirmed", see_reference(ref, "先列步骤，再补充说明。"))
        await answer(peer, peer_cid, "peer-has-no-pref", see_reference())
        await response_json(api.patch("/me", json={"use_memory": False}))
        await answer(api, cid, "disabled", see_reference())
        await response_json(api.patch("/me", json={"use_memory": True}))
        await response_json(api.post(f"/memories/{confirmed['id']}/forget"))
        await answer(api, cid, "revoked", see_reference())


async def test_typed_system_preferences_and_authorized_full_read(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        other = (await response_json(peer.get("/conversations/dara")))["id"]
        text = "".join(f"留存的是第 {i} 项合成上下文记录；" for i in range(300))
        text = text[:1650] + "\t" * 2300 + "。最终约束是不要使用珊瑚色。"
        long = await response_json(api.post("/memories", json={
            "kind": "preference", "summary": "有边界的合成长记忆", "text": text,
        }))
        language = await response_json(api.post("/memories", json={
            "kind": "preference", "summary": "对话语言", "text": "请用中文回答。",
        }))
        report = await response_json(api.post("/memories", json={
            "kind": "preference", "summary": "报告详略", "text": "brief", "tags": ["display.detail"],
        }))
        rules = await response_json(api.post("/memories", json={
            "kind": "preference", "summary": "可识别的有限规则", "text": (
                "使用橙色。工作日不要使用蓝色。在报告中使用表格。周末不要用项目符号。"
                "使用绿色。不要使用绿色。回顾虚构品牌色的历史。"
            ),
        }))
        long_ref, language_ref, report_ref = (f"memory:{item['id']}@{item['version']}" for item in (long, language, report))
        rules_ref = f"memory:{rules['id']}@{rules['version']}"

        def inspect(ctx):
            system_only = "\n".join(message["content"] for message in ctx.messages if message["role"] == "system")
            assert "请用中文回答。" not in system_only and "合成上下文记录" not in system_only
            catalog = {row["ref"]: row for row in context_part(ctx, manifest=True)["preferences"]}
            assert catalog[language_ref] == {
                "ref": language_ref, "scope": "conversation", "dimension": "language", "value": "zh",
            }
            assert catalog[report_ref] == {
                "ref": report_ref, "scope": "reports_only", "dimension": "detail", "value": "brief",
            }
            assert catalog[long_ref]["requires_data"] is True
            assert catalog[long_ref]["rules"] == [{"action": "color", "polarity": "avoid", "value": "coral"}]
            assert catalog[rules_ref]["rules"] == [
                {"action": "color", "polarity": "use", "value": "orange"},
                {"action": "color", "polarity": "avoid", "value": "blue", "condition": "weekdays"},
                {"action": "format", "polarity": "use", "value": "table", "condition": "in_reports"},
                {"action": "format", "polarity": "avoid", "value": "bullets", "condition": "weekends"},
            ]
            assert "虚构品牌色" not in system_only and "不要使用珊瑚色" not in system_only
            data = {row["ref"]: row for row in context_part(ctx)["preferences"]}
            assert data[language_ref]["text"] == "请用中文回答。"
            assert data[long_ref]["requires_original"] and not data[long_ref]["text"]
            return tool_step(("dialogue.read_preference", {"ref": long_ref}))

        def receipts(ctx):
            return [json.loads(message["content"].splitlines()[1])
                    for message in ctx.messages if message["role"] == "tool"]

        def next_page(ctx):
            receipt, = receipts(ctx)
            assert receipt["evidence"] == "confirmed_preference"
            assert receipt["next_offset"] == len(receipt["text"])
            return tool_step(("dialogue.read_preference", {"ref": long_ref, "offset": receipt["next_offset"]}))

        def use_original(ctx):
            first, last = receipts(ctx)
            assert last["next_offset"] is None and first["text"] + last["text"] == text
            assert "最终约束是不要使用珊瑚色。" in last["text"]
            return result_step("已重新核对偏好原文")

        model._script.extend([inspect, next_page, use_original])
        await response_json(send(api, cid, "请说一下我现在的边界", "full-pref"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert system.dialogue.preference_compactor.entries
        await response_json(api.patch("/me", json={"use_memory": False}))
        assert not system.dialogue.preference_compactor.entries

        def denial(ctx):
            assert "最终约束是不要使用珊瑚色。" not in str(ctx.messages)
            assert context_part(ctx, manifest=True)["preferences"] == []
            assert _ORIGINAL_DETAIL not in str(ctx.messages)
            assert "无权读取" in str(ctx.messages)
            return result_step("看不到这些偏好")

        for client, conv in ((api, cid), (peer, other)):
            model._script.extend([tool_step(("dialogue.read_preference", {"ref": long_ref})), denial])
            await response_json(send(client, conv, "请核对这一项", "no-full-pref"))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED


async def test_history_reads_confirmed_preference_turns_and_quoted_corrections_until_revoked(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        pref = await response_json(api.post("/memories", json={
            "kind": "preference", "summary": "合成偏好", "text": "请简短回答。",
        }))
        pref_ref = f"memory:{pref['id']}@{pref['version']}"

        async def chat(text, key, step, **links):
            model._script.append(step)
            turn = await response_json(send(api, cid, text, key, **links))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
            return turn

        first = await chat(
            "河狸园水温统计目前采用蓝色口径。", "first",
            result_step("蓝色口径采用摄氏度。" + "合成归档示意。" * 45 + "旧编号 84721。"),
        )
        first_ref = f"turn:{first['message_id'].split(':')[0]}@{first['task_id']}"
        correction = await chat("改成绿色口径，只算每周三的河狸园水温。", "correct",
                                result_step("更新为绿色口径，只计周三。现编号 58319。"), reply_to=first["reply_id"])
        correction_ref = f"turn:{correction['message_id'].split(':')[0]}@{correction['task_id']}"

        def recent_correction(ctx):
            recent = context_part(ctx)["recent_turns"]
            assert len(recent) == 2 and "旧编号" in recent[0]["assistant"]
            assert "只算每周三" in recent[1]["user"]
            assert recent[1]["kind"] == "revision_request"
            assert "Prefer the most recent explicit constraints" in ctx.messages[0]["content"]
            return result_step("下月仍按最新口径。")

        await chat("那下月呢？", "recent-correction", recent_correction)
        for index in range(10):
            await chat(f"另外聊一下岭南旅行的交通方案 {index}", f"other-{index}", result_step("某个交通方案。"))

        def latest_candidate(ctx):
            assert context_part(ctx)["history_candidates"][0]["ref"] == correction_ref
            return tool_step(("dialogue.read_history", {"ref": correction_ref}))

        def latest_answer(ctx):
            assert any("58319" in message["content"] for message in ctx.messages if message["role"] == "tool")
            return result_step("当前编号 58319。")

        model._script.extend([latest_candidate, latest_answer])
        await response_json(send(api, cid, "河狸园水温归档编号是多少？", "recall-current"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED

        def choose(ctx):
            data = context_part(ctx)
            assert data["history_candidates"][0]["ref"] == first_ref
            assert "84721" not in str(data)
            assert any("只算每周三" in item["user"] for item in data["history_summary"])
            assert "calculation_definition" in next(
                item["topics"] for item in context_part(ctx, manifest=True)["history_summary"] if item["ref"] == first_ref)
            return tool_step(("dialogue.search_history", {"query": "河狸园水温归档编号"}))

        def choose_from_search(ctx):
            search, = [message for message in ctx.messages if message["role"] == "tool"]
            results = json.loads(search["content"].splitlines()[1])
            assert results[0]["ref"] == first_ref
            return tool_step(("dialogue.read_history", {"ref": first_ref}))

        def read(ctx):
            assert "84721" in str(ctx.messages)
            return result_step("已读到归档编号 84721。")

        model._script.extend([choose, choose_from_search, read])
        recalled = await response_json(send(api, cid, "更正前最初的河狸园水温归档编号是多少？", "recall"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        stored = await system.dialogue.store.run_entry(recalled["task_id"])
        assert pref_ref in stored["body"]["personal_refs"]
        await response_json(api.post(f"/memories/{pref['id']}/forget"))

        def deny(ctx):
            data = context_part(ctx)
            assert first_ref not in str(data) and not data["preferences"]
            assert "84721" not in str(ctx.messages)
            assert "无权读取" in str(ctx.messages)
            return result_step("旧材料已不可用。")

        model._script.extend([tool_step(("dialogue.read_history", {"ref": first_ref})), deny])
        await response_json(send(api, cid, "还能核对河狸园水温编号吗？", "revoked-recall"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        saved = await system.dialogue.store.get("conversations", cid, ACTOR)
        assert first_ref not in str(saved["summary"])


async def test_utf8_budget_compacts_before_the_turn_count_limit(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        original = []
        for index in range(6):
            model._script.append(result_step("有待核对的计划。" * 230))
            turn = await response_json(send(api, cid, f"第{index}项报告的重点。" + "长段合成说明。" * 230, f"large-{index}"))
            original.append(f"turn:{turn['message_id'].split(':')[0]}@{turn['task_id']}")
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED

        def check(ctx):
            data = context_part(ctx)
            assert len(data["recent_turns"]) < 6
            assert len(canonical_json(data["recent_turns"]).encode()) <= RECENT_BYTES
            assert len(data["history_summary"]) >= 2 and data["history_summary"][0]["ref"] == original[0]
            assert "本轮禁用共享" in ctx.messages[1]["content"]
            return result_step("按本轮限制继续。")

        model._script.append(check)
        await response_json(send(api, cid, "请继续处理。本轮禁用共享。", "byte-budget"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
