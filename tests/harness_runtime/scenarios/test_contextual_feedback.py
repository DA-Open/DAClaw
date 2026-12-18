"""Observe the real transition from a user's reply to a later task's model input."""
import pytest

from harness.contracts import TaskStatus
from harness.personal.recommendations import ADVICE_POLICY
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..unit.test_repositories import repos
from .test_dialogue import clients, send
from .test_dialogue_memory import model_proposal
from .test_dialogue_preference_selection import _ask, _chat, _preference, _ref, _refs
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("feedback,update", [
    ("以后做配音交付时，我更偏好分轨文件。", "配音交付定在周五，接收方说还会修改独白。"),
    ("From now on, I prefer editable layers for animation handoffs.",
     "The animation handoff is on Friday. The client will revise the title."),
], ids=["zh", "en"])
async def test_confirmed_feedback_can_help_on_an_update_without_a_decision_keyword(repos, tmp_path, feedback, update):
    model = ScriptedModelAdapter([result_step("A draft."), result_step("OK.")])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await _chat(api)
        first = await response_json(send(api, cid, "整理一份清单。", "draft"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        await response_json(send(api, cid, feedback, "feedback", reply_to=first["reply_id"]))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        proposal, = (await response_json(api.get("/me/memory?include_text=true")))["candidates"]
        assert proposal["text"] == feedback
        assert not _refs(await _ask(system, model, api, update, "pending"))
        pref = await response_json(api.post(f"/memories/{proposal['id']}/confirm"))
        assert "advice.context" in pref["tags"]
        ctx = await _ask(system, model, api, update, "allowed")
        assert _refs(ctx) == [_ref(pref)] and ADVICE_POLICY in ctx.messages[1]["content"]
        assert _ref(pref) in ctx.messages[1]["content"]
        assert all(feedback not in m["content"] for m in ctx.messages[:2])
        await response_json(api.post(f"/memories/{pref['id']}/forget"))
        ctx = await _ask(system, model, api, update, "withdrawn")
        assert not _refs(ctx) and ADVICE_POLICY not in ctx.messages[1]["content"]


async def test_turn_limits_hold_before_storage_and_when_an_adapter_calls_history(repos, tmp_path):
    request = "Do not read my saved memories. I prefer a shorter response."
    model = ScriptedModelAdapter([result_step("OK."), tool_step(("dialogue.search_history", {"query": "crane"})),
                                  model_proposal("Always keep replies short.", "I prefer a shorter response.", offered=False)])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await _chat(api)
        for key, text in (("seed", "A crane needs repairs."), ("opt-out", request)):
            await response_json(send(api, cid, text, key))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        ctx = model.calls[-1]
        assert not any(t.name.startswith("dialogue.") for t in ctx.tool_specs)
        receipt = next(m["content"] for m in ctx.messages if m["role"] == "tool")
        assert "本轮未允许使用个人记忆" in receipt and "turn:msg_" not in receipt
        assert not (await response_json(api.get("/me/memory")))["candidates"]


async def test_unrequested_advice_does_not_follow_display_rules_or_a_temporary_exception(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        await _preference(api, "通用语言", "请用英文回答。")
        ctx = await _ask(system, model, api, "交接文件已经定稿。", "neutral")
        assert ADVICE_POLICY not in ctx.messages[1]["content"]
        assert not any(ref in ctx.messages[1]["content"] for ref in _refs(ctx))
        cid = await _chat(api)
        model._script.extend([result_step("Draft."), result_step("OK."), result_step("OK.")])
        original = await response_json(send(api, cid, "整理交接清单。", "draft"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        for key, text in (("once", "I prefer editable layers for this run only."),
                          ("other", "以后给同事推荐剪辑工具优先考虑批量导出。")):
            await response_json(send(api, cid, text, key, reply_to=original["reply_id"]))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert not (await response_json(api.get("/me/memory")))["candidates"]


async def test_manual_constraint_on_a_status_change_does_not_copy_private_text(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        text = "交接工程文件时，我优先保留可修改的矢量文件。"
        pref = await _preference(api, "工程文件交接", text)
        goal = "工程文件交接提前到了周三，接收方周四会修改插图。"
        ctx = await _ask(system, model, api, goal, "update")
        assert _refs(ctx) == [_ref(pref)]
        assert text not in ctx.messages[0]["content"] + ctx.messages[1]["content"]
        assert _ref(pref) in ctx.messages[1]["content"]
        for key, prefix in (("facts", "只列出日期。"), ("other", "替朋友整理。"),
                            ("decline", "禁止查阅和采用我之前保存的习惯。")):
            ctx = await _ask(system, model, api, prefix + goal, key)
            assert not _refs(ctx) and text not in str(ctx.messages)
            if key == "decline":
                assert not any(t.name.startswith("dialogue.") for t in ctx.tool_specs)


async def test_progress_comparison_does_not_authorize_an_extra_action(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        goal = "请梳理这段项目进展。交付前必须校对，原定日期提前了一天，复核人还没有收到文件。"
        live = await _ask(system, model, api, goal, "open")
        limited = await _ask(system, model, api, "只列出事实，不用建议。" + goal, "facts")
        assert live.messages[0] == limited.messages[0]
        assert live.tool_specs == limited.tool_specs
        assert len(model.calls) == 2
        assert "unmet" in live.messages[1]["content"] and "resolved" in live.messages[1]["content"]
        assert "unmet" not in limited.messages[1]["content"]
        for key, prefix in (("other", "我在帮同事整理。"), ("format", "只把现状列成表。")):
            ctx = await _ask(system, model, api, prefix + goal, key)
            assert "unmet" not in ctx.messages[1]["content"]
