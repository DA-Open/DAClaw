"""Private fact search through ordinary HTTP, the Worker and the tool gateway."""
import pytest

from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..unit.test_repositories import repos
from .test_dialogue import clients, context_part
from .test_private_fact_selection import deliver, tool_content
from .test_w6_s4b_memory import setup


async def fact(api, title, body):
    row = (await api.post("/memories", json={"kind": "fact", "summary": title, "text": body})).raise_for_status().json()
    return f"memory:{row['id']}@{row['version']}"


async def conversation(api):
    (await api.patch("/me", json={"use_memory": True})).raise_for_status()
    return (await api.post("/conversations", json={"title": "Concourse"})).raise_for_status().json()["id"]


@pytest.mark.asyncio
async def test_generic_summary_falls_back_to_owner_content_and_explicit_read(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, other, _):
        cid = await conversation(api)
        await conversation(other)
        own = await fact(api, "Operator shift", "校准窗口从下周三开始。值班编号 CR-38014。")
        foreign = await fact(other, "Other account", "校准窗口从下周四开始。值班编号 CR-64127。")

        def read(ctx):
            directory = tool_content(ctx)
            assert own in directory and foreign not in directory
            assert "Operator shift" in directory and "Other account" not in directory
            assert "CR-38014" not in directory and "CR-64127" not in directory
            return tool_step(("dialogue.read_fact", {"ref": own}))

        def answer(ctx):
            assert "CR-38014" in tool_content(ctx) and "CR-64127" not in tool_content(ctx)
            return result_step("CR-38014")

        model._script.extend([tool_step(("dialogue.search_facts", {"query": "校准窗口？"})), read, answer])
        assert await deliver(system, api, cid, "校准窗口的值班编号是什么？", "matching-body") == "CR-38014"


@pytest.mark.asyncio
async def test_body_match_ambiguity_preserves_clarification_gate(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await conversation(api)
        upper = await fact(api, "Upper intake", "泥沙处理的批号是 U-5184。")
        lower = await fact(api, "Lower intake", "泥沙处理的批号是 L-7240。")

        def narrow(ctx):
            directory = tool_content(ctx)
            assert "Upper intake" in directory and "Lower intake" in directory
            assert "ask_user_to_choose" in directory
            assert upper not in directory and lower not in directory
            assert "U-5184" not in directory and "L-7240" not in directory
            return tool_step(("dialogue.search_facts", {"query": "Lower intake"}))

        def read_without_choice(ctx):
            assert lower not in tool_content(ctx)
            return tool_step(("dialogue.read_fact", {"ref": lower}))

        def ask(ctx):
            assert "请先问清用户指的是哪一条" in tool_content(ctx)
            assert "L-7240" not in tool_content(ctx)
            return result_step("你指的是 Upper intake 还是 Lower intake？")

        model._script.extend([
            tool_step(("dialogue.search_facts", {"query": "泥沙处理"})), narrow, read_without_choice, ask,
        ])
        assert await deliver(system, api, cid, "泥沙处理的批号？", "body-ambiguous") == (
            "你指的是 Upper intake 还是 Lower intake？")


@pytest.mark.asyncio
@pytest.mark.parametrize("question", [
    "Review several relevant saved records and recommend a drainage plan.",
    "查阅几条相关记录后推荐排水方案。",
])
async def test_grounded_recommendation_can_read_several_explicitly_requested_records(repos, tmp_path, question):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await conversation(api)
        upper = await fact(api, "Upper intake", "Drainage requires a sealed inlet.")
        lower = await fact(api, "Lower intake", "Drainage requires an overflow valve.")

        def choose(ctx):
            directory = tool_content(ctx)
            assert upper in directory and lower in directory and "ask_user_to_choose" not in directory
            assert "sealed inlet" not in directory and "overflow valve" not in directory
            return tool_step(("dialogue.read_fact", {"ref": upper}), ("dialogue.read_fact", {"ref": lower}))

        def answer(ctx):
            assert "sealed inlet" in tool_content(ctx) and "overflow valve" in tool_content(ctx)
            return result_step("Use a sealed inlet and fit an overflow valve.")

        model._script.extend([tool_step(("dialogue.search_facts", {"query": "drainage", "multiple": True})), choose, answer])
        assert await deliver(system, api, cid, question, "review-several") == (
            "Use a sealed inlet and fit an overflow valve.")


@pytest.mark.asyncio
async def test_current_preference_replaces_and_revokes_in_fresh_ordinary_worker_context(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    question = "请给巡检报告安排结构。"
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await conversation(api)
        original = (await api.post("/memories", json={"kind": "preference", "summary": "巡检报告结构",
                          "text": "巡检报告采用蓝页顺序。"})).raise_for_status().json()
        old_ref = f"memory:{original['id']}@{original['version']}"

        def observe(ref, text):
            def step(ctx):
                prefs = context_part(ctx)["preferences"]
                assert [item["ref"] for item in prefs] == ([ref] if ref else [])
                assert ("蓝页" in str(prefs)) is (text == "蓝页")
                assert ("白页" in str(prefs)) is (text == "白页")
                return result_step("已安排巡检报告。")

            return step

        model._script.append(observe(old_ref, "蓝页"))
        await deliver(system, api, cid, question, "before-edit")
        updated = (await api.post(f"/memories/{original['id']}/revise", json={
            "summary": "巡检报告结构", "text": "巡检报告改用白页顺序。", "tags": [],
        })).raise_for_status().json()
        new_ref = f"memory:{updated['id']}@{updated['version']}"
        assert updated["version"] == original["version"] + 1
        model._script.append(observe(new_ref, "白页"))
        await deliver(system, api, await conversation(api), question, "after-edit")
        (await api.post(f"/memories/{updated['id']}/forget")).raise_for_status()
        model._script.append(observe(None, None))
        await deliver(system, api, await conversation(api), question, "after-forget")
