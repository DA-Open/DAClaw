"""Normal HTTP and worker regression for anchored dialogue and authoritative reads."""
import json

import pytest

from harness.contracts import MemoryKind, MemoryStatus, StaleLease, TaskStatus, canonical_json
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
            tool_step(("public.read_page", {"url": foreign})),
            tool_step(("public.read_page", {"url": source})),
            lambda ctx: result_step("清洁后应擦干。[维护手册](" + source + ")")
                if "清洁后应彻底擦干" in str(ctx.messages) else result_step("未读取"),
        ])
        sent = await response_json(send(api, cid, "查一下" + requested, "web-search"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert [kind for kind, _ in calls] == ["search", "search", "read"]
        assert all(requested in query and "查一下" not in query for _, query in calls[:2])
        assert calls[-1] == ("read", source)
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
        assert len(calls) == 6 and calls[-1] == ("read", source)
        assert all("会话中的私有主题" not in value for _, value in calls)

        public_question = "上海博物馆东馆这周的开放时间有变化吗？"
        def public_page(ctx):
            assert "索引摘要" in str(ctx.messages)
            return tool_step(("public.read_page", {"url": source}))

        model._script.extend([public_page, result_step("已查公开来源。")])
        await response_json(send(api, cid, public_question, "natural-current"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        fresh = [value for kind, value in calls[6:] if kind == "search"]
        assert len(fresh) == 2 and all("上海博物馆东馆" in value and "开放时间" in value for value in fresh)
        assert fresh[0] != fresh[1]

        model._script.extend([tool_step(("public.search_web", {"query": "这周的开放时间"})), result_step("留在会话内。")])
        await response_json(send(api, cid, "我附件里的会所这周的开放时间有变化吗？", "private-current"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert len(calls) == 9 and calls[-1] == ("read", source)


async def test_automatic_public_plan_keeps_scope_across_followups_and_blocks_private_turns(repos, tmp_path, monkeypatch):
    from harness.runtime.models import ModelConfig, OpenAIChatAdapter, OpenAIResponsesAdapter
    from harness.tools.connectors import dialogue_evidence

    opening = "https://exchange.example.org/market"
    reporting = "https://news.example.net/market"
    calls = []
    clock = Clock()

    async def search(query):
        calls.append(query)
        url = opening if "交易所" in query or "official" in query else reporting
        return {"provider": "fixture", "results": [
            {"url": url, "title": "合成公开来源", "snippet": "合成开盘数值 3264",
             "date": "2026-11-13", "date_kind": "trading_day", "observed_at": "2026-11-13T09:30:00+08:00"},
            {"url": "https://yesterday.example.com/stale", "title": "合成旧值 127",
             "date": "2026-11-12", "date_kind": "trading_day"},
        ]}

    async def no_html(url):
        pytest.fail(f"structured observations do not require HTML reads: {url}")

    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    monkeypatch.setattr(dialogue_evidence, "read_public_page", no_html)
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=clock)

    def first_model_step(ctx):
        content = str(ctx.messages)
        assert "compare_claim_dates_and_values" in content
        assert "exchange.example.org" in content and "news.example.net" in content
        assert "trading_day" in content and "observed_at" in content and "retrieved_at" in content
        assert "合成开盘数值 3264" in content and "合成旧值 127" not in content
        assert "public.search_web" not in {tool.name for tool in ctx.tool_specs}
        config = ModelConfig(provider="openai", model="synthetic")
        chat = OpenAIChatAdapter(config, client=object()).build_request(ctx)["messages"]
        responses = OpenAIResponsesAdapter(config, client=object()).build_request(ctx)["input"]
        assert chat[-1]["role"] == responses[-1]["role"] == "user"
        assert "Server public verification receipt" in chat[-1]["content"]
        assert responses[-1]["content"] == chat[-1]["content"]
        assert "call_dara_public_verification" not in str(chat + responses)
        return result_step("已按 2026-11-13 核对。")

    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        questions = ("给我一份今日股市早报", "A股", "再看一下", "上证指数今天多少", "分析一下今日开盘数据")
        for index, question in enumerate(questions):
            model._script.append(first_model_step)
            item = await response_json(send(api, cid, question, f"live-market-{index}"))
            assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
            assert "按 2026-11-13 核对" in (await page(api, cid, around=item["reply_id"]))["items"][-1]["text"]
            task = await system.tasks.get(ACTOR.scope_id, item["task_id"])
            assert task.usage.model_calls == task.usage.tool_calls == 1
            action, = await repos.actions.list_for_task(item["task_id"])
            assert action.tool == "public.search_web" and action.logical_key == "step-0.0"
        assert len(calls) == 10
        assert all(query.startswith("2026-11-13 ") for query in calls)
        assert all(query.endswith("交易所 开盘") for query in calls[::2])
        assert all("A股" in query for query in calls), calls
        assert "上证指数" in calls[6] and calls[7].endswith("市场行情 实时")
        assert not any(word in query for query in calls for word in ("给我一份", "分析一下", "再看一下", "多少"))

        for index, question in enumerate(("今日股市早报，不要联网", "用我的附件查今日股市", "再看一下")):
            model._script.extend([tool_step(("public.search_web", {"query": question})), result_step("没有发送公开查询。")])
            await response_json(api.post(f"/conversations/{cid}/messages",
                headers={"Idempotency-Key": f"no-live-{index}"},
                json={"text": question, "skills": ["web_search"]} if index < 2 else {"text": question}))
            assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert len(calls) == 10

        another = (await response_json(api.post("/conversations", json={"title": "合成普通测试"})))["id"]
        model._script.append(result_step("ordinary reply"))
        plain = await response_json(send(api, another, "Describe how a train timetable works.", "ordinary"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert len(calls) == 10 and not await repos.actions.list_for_task(plain["task_id"])


@pytest.mark.parametrize(("checkpoint_saved", "stage"), [(False, "search"), (True, "search"),
                                                            (False, "pages"), (True, "pages")])
async def test_public_search_recovers_step_zero_without_repeating_requests(repos, tmp_path, monkeypatch,
                                                                           checkpoint_saved, stage):
    from harness.personal.web_page import PageSnapshot
    from harness.tools.connectors import dialogue_evidence

    clock = Clock()
    calls, pages = [], []
    url = "https://museum.example.org/current"

    async def search(query):
        calls.append(query)
        return {"provider": "fixture", "results": [{"url": url, "title": "当前展馆", "snippet": "展馆介绍"}]}

    async def read(target):
        pages.append(target)
        return PageSnapshot("当前展馆", "闭馆日期已调整", "body-digest")

    def answer(ctx):
        assert "闭馆日期已调整" in str(ctx.messages)
        return result_step("已查到公开来源。")

    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    monkeypatch.setattr(dialogue_evidence, "read_public_page", read)
    model = ScriptedModelAdapter([answer])
    system = setup(tmp_path, repos, model, clock=clock)
    save = repos.tasks.checkpoint

    async def interrupt_after_gateway(lease, ref, now):
        checkpoint = json.loads((await system.artifacts.read(ref, ACTOR)).content)["checkpoint"]
        if (checkpoint["stage"] == "tools_completed" and checkpoint["step_id"].endswith(".step-0")
                and bool(pages) == (stage == "pages")):
            if checkpoint_saved:
                await save(lease, ref, now)
            raise StaleLease("test interruption after the public search reached the durable action")
        await save(lease, ref, now)

    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        item = await response_json(send(api, cid, "今天合成展馆开放时间？", "automatic-search-resume"))
        with monkeypatch.context() as interrupted:
            interrupted.setattr(repos.tasks, "checkpoint", interrupt_after_gateway)
            assert (await system.worker(worker_id="before-search-restart").run_once()).lease_lost
        assert len(calls) == 2 and not model.calls
        original = await repos.actions.list_for_task(item["task_id"])
        assert len(original) == (2 if stage == "pages" else 1)
        clock.advance(61)
        assert await repos.tasks.reclaim_expired(clock(), 3) == 1
        assert (await system.worker(worker_id="after-search-restart").run_once()).status == TaskStatus.SUCCEEDED
        assert len(calls) == 2 and len(model.calls) == 1
        assert pages == [url]
        actions = await repos.actions.list_for_task(item["task_id"])
        assert len(actions) == 2 and all(action in actions for action in original)
        task = await system.tasks.get(ACTOR.scope_id, item["task_id"])
        assert task.usage.model_calls == 1 and task.usage.tool_calls == 2


@pytest.mark.parametrize("enabled", [True, False])
async def test_public_search_respects_policy_and_exposes_missing_evidence(repos, tmp_path, monkeypatch, enabled):
    from harness.app import build_system
    from harness.config import HarnessConfig
    from harness.tools.connectors import dialogue_evidence

    calls = []

    async def unavailable(query):
        calls.append(query)
        raise ConnectionError("synthetic public provider unavailable")

    def answer(ctx):
        content = str(ctx.messages)
        assert ("Server public verification receipt" in content) == enabled
        if enabled:
            assert '"verification":"no_evidence"' in content and '"search_errors":2' in content
        assert "public.search_web" not in {tool.name for tool in ctx.tool_specs}
        return result_step("今日开盘数值尚未核实。")

    monkeypatch.setattr(dialogue_evidence, "search_web", unavailable)
    model = ScriptedModelAdapter([answer])
    clock = Clock()
    policy = {"users": {ACTOR.scope_id: {"main": {"paths": []}}},
              "disabled_tools": [] if enabled else ["public.search_web"]}
    system = build_system(HarnessConfig(artifact_root=tmp_path / "artifacts"), model, repos=repos, clock=clock,
                          policy_spec=policy)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        item = await response_json(send(api, cid, "上证指数今日开盘多少", "unavailable-open"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert len(calls) == (2 if enabled else 0)
        task = await system.tasks.get(ACTOR.scope_id, item["task_id"])
        assert task.usage.tool_calls == int(enabled) and task.usage.model_calls == 1


async def test_public_research_reads_two_html_sources_and_synthesizes_advice(repos, tmp_path, monkeypatch):
    from types import SimpleNamespace

    import httpx

    from harness.contracts import ToolResult
    from harness.personal import web_page
    from harness.tools.connectors import dialogue_evidence

    primary = "https://weather.example.org/beijing"
    independent = "https://transit.example.net/advisory"
    blocked = "https://news.example.com/notice"
    queries, fetched = [], []
    all_hits = [
        {"url": primary, "title": "公开气象", "snippet": "只有索引文字"},
        {"url": independent, "title": "公开出行", "snippet": "只有另一条索引文字"},
        {"url": blocked, "title": "无法读取的公告", "snippet": "不要当已读正文"},
        {"url": "https://127.0.0.1/private", "title": "不合规", "snippet": "禁止访问"},
    ]

    async def search(query):
        queries.append(query)
        return {"provider": "fixture", "results": all_hits}

    async def pinned_address(url):
        assert url.host in {"weather.example.org", "transit.example.net", "news.example.com"}
        return "93.184.216.34"

    async def html(request):
        host = request.headers["Host"]
        fetched.append(host)
        if host == "news.example.com":
            return httpx.Response(503)
        text = ("气象台正文：15:00 起有合成阵雨。" if host == "weather.example.org"
                else "交通正文：室内线路仍正常，露天线路可能延误。")
        body = f"<title>{host}</title><article>{text}</article><script>never-visible</script>"
        assert request.url.host == "93.184.216.34"
        return httpx.Response(200, stream=httpx.ByteStream(body.encode()), headers={"Content-Type": "text/html; charset=utf-8"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(web_page, "_address", pinned_address)
    monkeypatch.setattr(web_page, "httpx", SimpleNamespace(
        AsyncClient=lambda **options: real_client(transport=httpx.MockTransport(html), **options),
        URL=httpx.URL, Request=httpx.Request, InvalidURL=httpx.InvalidURL, HTTPError=httpx.HTTPError,
    ))
    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    clock = Clock()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=clock)

    def research(ctx):
        content = str(ctx.messages)
        assert "Public page reads: 2 of 3" in content
        assert "15:00 起有合成阵雨" in content and "室内线路仍正常" in content
        assert "never-visible" not in content and "127.0.0.1/private" not in content
        return tool_step(("public.search_web", {"query": "access"}))

    def try_duplicate(ctx):
        assert "公共交通 无障碍 到达" in str(ctx.messages)
        return tool_step(("public.search_web", {"query": "injected-private-sentinel"}))

    def answer(ctx):
        assert "气象台正文" in str(ctx.messages) and "交通正文" in str(ctx.messages)
        return result_step(f"建议优先室内路线，15:00 前出发。[气象预报]({primary}) · [出行公告]({independent})")

    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        model._script.extend([research, try_duplicate, answer])
        item = await response_json(send(api, cid, "今天北京博物馆开放时间，适合出门吗？", "live-weather"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        reply = (await page(api, cid, around=item["reply_id"]))["items"][-1]["text"]
        assert primary in reply and independent in reply and blocked not in reply
        assert len(queries) == 3 and "公共交通 无障碍 到达" in queries[-1]
        assert all("北京博物馆" in query and "适合出门" not in query and "sentinel" not in query for query in queries)
        assert fetched == ["weather.example.org", "transit.example.net", "news.example.com"]
        actions = await repos.actions.list_for_task(item["task_id"])
        assert len(actions) == 6
        assert {a.logical_key for a in actions if a.tool == "public.read_page"} == {"step-0.1", "step-0.2", "step-0.3"}
        bodies = []
        for action in actions:
            if action.tool == "public.read_page" and action.status.value == "succeeded":
                receipt = ToolResult.model_validate_json((await system.artifacts.read(action.result_ref, ACTOR)).content)
                assert receipt.data["evidence_kind"] == "page_body" and receipt.data["retrieved_at"]
                bodies.append(receipt.data["body_sha256"])
        assert len(set(bodies)) == 2

        model._script.append(answer)
        await response_json(send(api, cid, "再看一下", "weather-followup"))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        assert all("北京博物馆" in query for query in queries[-2:])


async def test_public_research_domains_extract_distinct_query_terms():
    from harness.dialogue_web import search_plan

    clock = Clock()
    cases = (
        ("北京故宫门票怎么预约？", "travel", ("官网", "游览须知")),
        ("比较一下最新 Python 与 Node.js 技术产品", "technology", ("发布说明", "对比评测")),
        ("目前欧盟最新隐私政策有什么变化", "news_policy", ("生效时间", "独立报道")),
        ("最新检索增强生成研究进展", "research", ("近期论文", "综述")),
        ("What is the Cambridge train service timetable today?", "general", ("official sources", "independent evidence")),
    )
    for question, intent, facets in cases:
        plan = await search_plan(None, ACTOR, {"kind": "ordinary"}, {"body": {"mode": "text", "text": question}}, clock())
        assert plan is not None and plan.intent == intent, (question, plan)
        assert all(facet in query and question.rstrip("？?") not in query
                   for facet, query in zip(facets, plan.queries, strict=True)), plan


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
        # The relevant fact must survive more than one page of newer records.
        for index in range(34):
            await response_json(api.post("/memories", json={
                "kind": "fact", "text": f"日常信息 {index}", "summary": f"日常信息 {index}",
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

@pytest.mark.parametrize("model_calls,reserve", [(1, 1), (1, 0), (2, 1)])
async def test_single_call_dialogue_uses_only_available_tools(repos, tmp_path, model_calls, reserve):
    from harness.app import build_system
    from harness.config import BudgetReminderConfig, HarnessConfig
    from harness.contracts import Limits

    model = ScriptedModelAdapter([result_step("A"), result_step("B")])
    system = build_system(
        HarnessConfig(artifact_root=tmp_path / "artifacts", data_version_root=tmp_path / "versions",
                      default_limits=Limits(max_model_calls=model_calls, max_tool_calls=1),
                      budget_reminder=BudgetReminderConfig(reserve_model_calls=reserve)),
        model, repos=repos, policy_spec={"users": {ACTOR.scope_id: {"main": {"paths": [str(tmp_path)]}}}},
    )
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.post("/conversations", json={"title": "Inventory"})))["id"]
        for key, question in (("first", "Summarize the supplied stock list."), ("later", "What did I ask about?")):
            await response_json(send(api, cid, question, key))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
    first, later = model.calls
    tools = {t.name for t in first.tool_specs}
    policy = first.messages[0]["content"]
    if model_calls == reserve:
        assert tools == {"submit_result"}
        assert "submit_result.summary" in policy and "untrusted" in policy
        assert all(name not in policy for name in ("dialogue.", "public.", "background_results.", "trading_day"))
    else:
        assert "dialogue.search_history" in tools and "dialogue.search_history" in policy
    assert context_part(later)["recent_turns"]
    assert "DARA_CONTEXT_MANIFEST_V1" in later.messages[0]["content"]


async def test_single_call_new_chat_keeps_saved_fact_boundary(repos, tmp_path):
    from harness.app import build_system
    from harness.config import HarnessConfig
    from harness.contracts import Limits

    model = ScriptedModelAdapter()
    system = build_system(
        HarnessConfig(artifact_root=tmp_path / "artifacts", data_version_root=tmp_path / "versions",
                      default_limits=Limits(max_model_calls=1, max_tool_calls=1)),
        model, repos=repos, policy_spec={"users": {ACTOR.scope_id: {"main": {"paths": [str(tmp_path)]}}}},
    )
    async with system.lifespan(), clients(system) as (api, _, __):
        async def first_turn(key, question="What is my supplier registration code?"):
            cid = (await response_json(api.post("/conversations", json={"title": "Suppliers"})))["id"]
            model._script.append(result_step("I can't verify the code."))
            await response_json(send(api, cid, question, key))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
            ctx = model.calls[-1]
            assert {tool.name for tool in ctx.tool_specs} == {"submit_result"}
            assert not ctx.memory_refs and _FACT_DETAIL not in str(ctx.messages)
            assert "Supplier registration" not in str(ctx.messages)
            return ctx.messages[0]["content"]

        fact = await response_json(api.post("/memories", json={
            "kind": "fact", "text": _FACT_DETAIL, "summary": "Supplier registration",
        }))
        policy = await first_turn("saved")
        assert "dialogue.search_facts" in policy and "dialogue.read_fact" in policy
        assert "dialogue." not in await first_turn("private", "Do not use memory. List the supplied codes.")
        await response_json(api.patch("/me", json={"use_memory": False}))
        assert "dialogue." not in await first_turn("disabled")
        await response_json(api.patch("/me", json={"use_memory": True}))
        await response_json(api.post(f"/memories/{fact['id']}/forget"))
        assert "dialogue." not in await first_turn("forgotten")
