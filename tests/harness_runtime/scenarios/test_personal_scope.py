"""Shared personal memory scope at scheduling and real dialogue boundaries."""

from datetime import timedelta

import pytest

from harness.dialogue_web import permits_public_body
from harness.personal import recommendations
from harness.personal.scheduled_preferences import paper_preferences
from harness.personal.dialogue_profile import prompt_preferences
from harness.runtime.models import ScriptedModelAdapter

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, context_part
from .test_dialogue_preference_selection import _ask, _preference, _ref, _refs
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup


@pytest.mark.parametrize("text, expected", [
    ("给同事查近期会议论文", False),
    ("帮我给我的家人挑一条通勤路线", False),
    ("替另一个用户安排会议", False),
    ("Find papers for my colleague", False),
    ("My roommate needs a quiet route. Which one should I choose?", False),
    ("Pick a gift for Alex", False),
    ("Read only the facts, no suggestions.", False),
    ("不要读取我的记忆，帮我选一个显示器", False),
    ("为我自己的项目选择数据工具", True),
    ("为我的项目查论文", True),
    ("Find examples for Python", True),
    ("Compare tools for New York public records", True),
    ("帮我挑一套通勤装备", True),
])
def test_scope_contract(text, expected):
    assert recommendations.personal_scope(text) is expected


@pytest.mark.asyncio
async def test_dialogue_and_subscription_share_personal_scope_and_current_revisions(repos, tmp_path):
    clock = Clock()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=clock)
    topic = "帮我选择周末陶艺釉料"
    async with system.lifespan(), clients(system) as (api, peer, _):
        own = await _preference(api, "陶艺釉料", "陶艺釉料长期优先无铅配方。")
        other = await _preference(api, "陶艺釉料", "给朋友选陶艺釉料时优先桃红色。")
        temporary = await _preference(api, "陶艺釉料", "仅这次陶艺釉料选亮紫色。")
        unrelated = await _preference(api, "夜间潜水", "我喜欢有夜光刻度的潜水表。")
        language = await _preference(api, "对话语言", "请用中文回答。")
        await _preference(peer, "陶艺釉料", "合成异主内容。")
        expired = await _preference(api, "陶艺釉料", "过期的合成内容。",
                                    expires_at=(clock() + timedelta(seconds=2)).isoformat())
        clock.advance(3)

        async def inspect(goal, key, allowed, expected_values):
            context = await _ask(system, model, api, goal, key)
            assert set(_refs(context)) == {_ref(row) for row in allowed} | {_ref(language)}
            assert await recommendations.context_preferences(system.dialogue, ACTOR, goal) == expected_values
            return context

        await inspect(topic, "own", [own], ["陶艺釉料长期优先无铅配方。"])
        await inspect("给同事选择周末陶艺釉料", "third-party", [], [])
        await inspect("只告诉我这两种陶艺釉料的成分", "facts", [], [])
        await inspect("帮我选一双登山袜", "unrelated", [], [])
        assert not await recommendations.context_preferences(system.dialogue, ACTOR, "不用记忆，" + topic)
        reviewed = await _ask(system, model, api, "请查看我保存的夜间潜水偏好", "owner-review")
        assert _ref(unrelated) in _refs(reviewed)
        await response_json(api.get(f"/memories/{unrelated['id']}"))

        amended = await response_json(api.post(f"/memories/{own['id']}/revise", json={
            "summary": "陶艺釉料", "text": "陶艺釉料目前优先低温配方。", "tags": [],
        }))
        await inspect(topic, "amended", [amended], ["陶艺釉料目前优先低温配方。"])
        await response_json(api.post(f"/memories/{amended['id']}/forget"))
        after = await inspect(topic, "forgotten", [], [])
        assert all(_ref(record) not in str(after.messages) for record in (other, temporary, expired))


@pytest.mark.asyncio
async def test_instruction_words_do_not_link_unrelated_preferences(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=Clock())
    async with system.lifespan(), clients(system) as (api, _, __):
        train = await _preference(api, "night train", "I prefer a quiet sleeper compartment.")
        await _preference(api, "recommend options for my stencil", "I choose a reusable stencil.")
        ctx = await _ask(system, model, api, "Can you recommend options for my night train?", "matching")
        assert _refs(ctx) == [_ref(train)]
        ctx = await _ask(system, model, api, "Can you recommend options for my teapot?", "different")
        assert not _refs(ctx)
        assert await recommendations.context_preferences(system.dialogue, ACTOR,
                                                          "Can you recommend options for my night train?") == [
            "I prefer a quiet sleeper compartment.",
        ]
        assert not await recommendations.context_preferences(system.dialogue, ACTOR,
                                                               "Can you recommend options for my teapot?")


def test_paper_preferences_keep_explicit_constraints_and_share_recipient_filter():
    values = ["我的研究方向是持续索引", "My colleague prefers sparse storage research",
              "仅这次优先向量检索论文"]
    assert paper_preferences(values, instruction="为我的项目查论文", once=False).preferred == ("持续索引",)
    assert paper_preferences(values, instruction="Find papers for PostgreSQL", once=False).preferred == ("持续索引",)
    result = paper_preferences(values, instruction="给同事查论文，只选综述论文", once=False)
    assert result.preferred == () and result.exclusive == ("综述",)


@pytest.mark.asyncio
async def test_contextual_advice_marks_only_matched_current_personal_preferences(repos, tmp_path, monkeypatch):
    model = ScriptedModelAdapter()
    clock = Clock()
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        relevant = await _preference(api, "版画装裱", "以后建议版画装裱时优先可拆的方案。", tags=["advice.context"])
        unrelated = await _preference(api, "泳道预约", "以后优先选择清晨泳道。", tags=["advice.context"])
        expired = await _preference(api, "版画装裱", "这是已经过期的装裱方案。", tags=["advice.context"],
                                    expires_at=(clock() + timedelta(seconds=1)).isoformat())
        clock.advance(2)
        calls = []
        read = system.dialogue.delivery.memory.read

        async def record_read(scope, actor, memory_id, **kwargs):
            calls.append(memory_id)
            return await read(scope, actor, memory_id, **kwargs)

        monkeypatch.setattr(system.dialogue.delivery.memory, "read", record_read)
        context = await _ask(system, model, api, "请推荐版画装裱方案", "contextual-match")
        row, = [row for row in context_part(context)["preferences"] if row["ref"] == _ref(relevant)]
        assert row["contextual_advice"] is True
        assert unrelated["id"] not in calls and expired["id"] not in calls

        for goal, project in [
            ("请查看我保存的版画装裱偏好", False),
            ("给同事推荐版画装裱方案", False),
            ("请推荐版画装裱方案", True),
            ("不使用我的偏好，推荐版画装裱方案", False),
            ("请推荐室内观展路线", False),
        ]:
            found = await prompt_preferences(system.dialogue, ACTOR, goal, project=project)
            assert all("contextual_advice" not in item for item in found.values())
            if goal.startswith("请查看"):
                assert relevant["id"] in found

@pytest.mark.parametrize("goal, allow_memory, allow_preferences", [
    ("不想参考和访问已经保存的习惯，帮我挑一个温室。", False, False),
    ("禁止查阅和采用我之前保存的习惯。", False, False),
    ("不采纳旧的偏好，帮我选一个。", False, False),
    ("不采用旧格式。请按我的偏好来比较。", True, True),
    ("别读取或套用我本人之前保存的偏好，比较这两款货架。", False, False),
    ("不用按我原来的设定，替导师比较巡检设备。", False, False),
    ("Without reading or applying my saved habits, help choose a case.", False, False),
    ("Do not access and reuse my previously saved settings. Compare the options.", False, False),
    ("只想弄清二次确认的定义。", True, False),
    ("仅将会议进度列成清单。", True, False),
    ("Only summarize the outstanding items.", True, False),
    ("缓冲区的定义是什么？", True, False),
    ("What does read amplification mean?", True, False),
    ("Please define a checksum.", True, False),
    ("客观对比两种托架的成本。", True, False),
    ("Compare the cases objectively.", True, False),
    ("Provide an impartial comparison of the cases.", True, False),
    ("解释这个概念，再根据我以前的偏好推荐一套。", True, True),
    ("客观比较报价，再结合我的偏好推荐。", True, True),
    ("Compare prices objectively, then recommend one based on my preferences.", True, True),
    ("Do not compare with the retail price. Use my saved preferences to choose.", True, True),
    ("别访问厂商网页，参考我的长期习惯帮我选。", True, True),
    ("Don't access settings. Use my saved preferences.", True, True),
    ("不要查看设置页，请按之前的偏好选择。", True, True),
    ("从客观角度对比两个转接头。", True, False),
])
def test_preference_scope_respects_linked_refusals_and_factual_limits(goal, allow_memory, allow_preferences):
    assert recommendations.no_memory(goal) is not allow_memory
    assert recommendations.personal_scope(goal) is allow_preferences


@pytest.mark.asyncio
async def test_weak_han_match_needs_independent_action_evidence_in_both_paths(repos, tmp_path, monkeypatch):
    model = ScriptedModelAdapter()
    clock = Clock()
    system = setup(tmp_path, repos, model, clock=clock)
    goal = "请比较阳台育苗架的承重方案"
    async with system.lifespan(), clients(system) as (api, peer, _):
        summary = "关于阳台摆放的一点想法"
        good_body = "育苗架优先选能核验承重的款式。"
        supported = await _preference(api, summary, good_body)
        echo = await _preference(api, summary, "优先选阳台上颜色柔和的款式。")
        factual = await _preference(api, summary, "育苗架的承重以产品铭牌为准。")
        unknown_source = await _preference(api, "其他收纳日志", "育苗架优先选承重可核验的款式。")
        expired = await _preference(api, summary, good_body, expires_at=(clock() + timedelta(seconds=1)).isoformat())
        foreign = await _preference(peer, summary, good_body)
        strong_body = "育苗架优先选择可换底板的结构。"
        strong = await _preference(api, "育苗架承重等级", strong_body)
        display = await _preference(api, "育苗架回答格式", "请用中文回答。")
        legacy = await _preference(api, "图表配色", "我喜欢珊瑚色。")
        clock.advance(2)
        reads = []
        read = system.dialogue.delivery.memory.read

        async def record_read(scope, actor, memory_id, **kwargs):
            reads.append(memory_id)
            return await read(scope, actor, memory_id, **kwargs)

        monkeypatch.setattr(system.dialogue.delivery.memory, "read", record_read)
        context = await _ask(system, model, api, goal, "weak-topical")
        rows = {row["ref"]: row for row in context_part(context)["preferences"]}
        assert rows[_ref(supported)]["contextual_advice"] is True
        assert rows[_ref(strong)]["contextual_advice"] is True
        assert "contextual_advice" not in rows[_ref(display)] and "contextual_advice" not in rows[_ref(legacy)]
        assert all(_ref(item) not in rows for item in (echo, factual, unknown_source, expired, foreign))
        assert not {expired["id"], foreign["id"]} & set(reads)

        reads.clear()
        assert await recommendations.context_preferences(system.dialogue, ACTOR, goal) == [strong_body, good_body]
        assert not {unknown_source["id"], expired["id"], foreign["id"]} & set(reads)

        for goal in ("客观比较阳台育苗架的承重方案", "请说明阳台育苗架的定义", "给同事比较阳台育苗架的承重方案"):
            found = await prompt_preferences(system.dialogue, ACTOR, goal)
            assert not {supported["id"], strong["id"]} & found.keys()
            assert not await recommendations.context_preferences(system.dialogue, ACTOR, goal)


def test_extended_memory_refusal_does_not_relax_public_privacy():
    text = "不要沿用我的已存习惯，查询今天上海的天气。"
    assert recommendations.no_memory(text)
    assert not permits_public_body({"mode": "text", "text": text})
    assert permits_public_body({"mode": "text", "text": "不用我的记忆，查询今天上海的天气。"})


@pytest.mark.asyncio
async def test_scheduled_weak_preference_checks_are_bounded(repos, tmp_path, monkeypatch):
    system = setup(tmp_path, repos, ScriptedModelAdapter(), clock=Clock())
    async with system.lifespan(), clients(system) as (api, _, __):
        for index in range(7):
            await _preference(api, f"关于巢箱外观的杂记{index}", "巢箱优先用颜色淡的木料。")
        reads = []
        read = system.dialogue.delivery.memory.read

        async def record_read(scope, actor, memory_id, **kwargs):
            reads.append(memory_id)
            return await read(scope, actor, memory_id, **kwargs)

        monkeypatch.setattr(system.dialogue.delivery.memory, "read", record_read)
        result = await recommendations.context_preferences(system.dialogue, ACTOR, "比较野外巢箱的监测支架")
        assert not result and len(reads) == 4


@pytest.mark.parametrize("text,personal", [
    ("只要这三份清单。", False),
    ("我只需要两个数字。", False),
    ("这段过程仅需八分钟，梳理一下现状。", True),
    ("剩余的步骤只要20秒。请核对能否按期完成。", True),
])
def test_duration_is_not_a_request_for_facts_only(text, personal):
    assert recommendations.personal_scope(text) is personal


@pytest.mark.asyncio
async def test_a_direct_choice_can_use_an_authorized_preference_written_without_action_verbs(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        rule = "修复录音时我的标准是细节胜于安静。"
        record = await _preference(api, "录音修复备注", rule)
        prompt = "请帮我权衡录音修复的保真度和降噪力度。"
        ctx = await _ask(system, model, api, prompt, "choice")
        assert _refs(ctx) == [_ref(record)]
        assert _ref(record) in ctx.messages[1]["content"] and rule not in ctx.messages[1]["content"]
        clean = await _ask(system, model, api, "仅解释录音修复。", "definition")
        assert not _refs(clean)


@pytest.mark.parametrize("request_text", [
    "把我以前记录的习惯先排除，比较两种报价。",
    "给我分析选项。之前保存的偏好，这一次请别用。",
    "略过历史偏好，按本轮说明处理。",
    "我已保存的习惯别查也别读，帮我选。",
    "技术方案按时交。旧的偏好这次不考虑。",
    "Leave my saved preferences out of this decision.",
    "Ignore my earlier preferences. Compare the designs.",
    "My personal habits should be excluded for this turn.",
])
def test_exclusion_follows_the_memory_object_across_word_orders(request_text):
    assert recommendations.no_memory(request_text)
    assert not recommendations.personal_scope(request_text)
    assert not permits_public_body({"mode": "text", "text": request_text})


@pytest.mark.parametrize("request_text", [
    "请按已保存的习惯排除不适合的选项。",
    "排除旧版本，按我的偏好选择。",
    "不要忽略我的偏好，略过过期活动。",
    "请按个人习惯安排，别读取附件。",
    "Use my preferences to exclude the larger size.",
    "Do not ignore my saved preferences.",
    "Exclude last season's products. Check my preferences.",
])
def test_an_exclusion_with_a_different_object_keeps_current_consent(request_text):
    assert not recommendations.no_memory(request_text)


@pytest.mark.parametrize("request_text", [
    "What does a calibration mean? Please define the terms. Don't give personal recommendations.",
    "Define RSVP. I don't want any extra advice.",
    "Give the length and weight. No other suggestions.",
])
def test_constraint_in_a_separate_sentence_still_limits_the_answer(request_text):
    assert not recommendations.advice_allowed(request_text)


@pytest.mark.asyncio
async def test_recipient_only_exclusion_closes_reads_then_an_independent_turn_can_use_memory(repos, tmp_path, monkeypatch):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        text = "我安排工作午餐时优先选提供单点的餐厅。"
        personal = await _preference(api, "工作午餐备选", text, tags=["advice.context"])
        old = await _preference(api, "工作午餐口味", "工作午餐我喜欢酸口。")
        await response_json(api.post(f"/memories/{old['id']}/forget"))
        await _preference(api, "客户邮件", "给客户的邮件用英文。")
        store = system.dialogue.delivery.memory
        original = store.read
        reads = []

        async def recorded(*args, **kwargs):
            reads.append(args[2])
            return await original(*args, **kwargs)

        monkeypatch.setattr(store, "read", recorded)
        question = "替同事写工作午餐确认。此前保存的习惯，这次请排除。"
        ctx = await _ask(system, model, api, question, "for-other")
        assert not _refs(ctx) and not reads
        assert not any(t.name.startswith("dialogue.") for t in ctx.tool_specs)
        own = await _ask(system, model, api, "帮我选工作午餐。", "own")
        assert _refs(own) == [_ref(personal)] and old["id"] not in reads
