"""Ordinary HTTP dialogue and Worker checks for private fact selection."""
import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..unit.test_repositories import repos
from .test_dialogue import clients, page, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup


pytestmark = pytest.mark.asyncio
_EAST = "校验台东楼记录"
_WEST = "校验台西楼记录"
_EAST_DETAIL = "ordinal-e-25740"
_WEST_DETAIL = "ordinal-w-59133"


async def seed(api):
    (await api.patch("/me", json={"use_memory": True})).raise_for_status()
    refs = []
    for name, value in ((_EAST, _EAST_DETAIL), (_WEST, _WEST_DETAIL)):
        row = await response_json(api.post("/memories", json={
            "kind": "fact", "summary": name, "text": "正文编号 " + value, "tags": ["校验台"],
        }))
        refs.append(f"memory:{row['id']}@{row['version']}")
    cid = (await response_json(api.post("/conversations", json={"title": "普通的合成对话"})))["id"]
    return cid, refs


async def deliver(system, api, cid, prompt, key):
    turn = await response_json(send(api, cid, prompt, key))
    assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
    return (await page(api, cid, around=turn["reply_id"], limit=1))["items"][-1]["text"]


def tool_content(ctx):
    return "\n".join(message["content"] for message in ctx.messages if message["role"] == "tool")


@pytest.mark.parametrize("question", ["校验台记录里的编号是多少？", "不用比较两条，校验台记录里的编号是多少？"])
async def test_ambiguous_fact_search_cannot_be_narrowed_by_a_guessed_title(repos, tmp_path, question):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid, (east, west) = await seed(api)

        def narrow(ctx):
            text = tool_content(ctx)
            assert _EAST in text and _WEST in text
            assert east not in text and west not in text and "ask_user_to_choose" in text
            assert _EAST_DETAIL not in text and _WEST_DETAIL not in text
            return tool_step(("dialogue.search_facts", {"query": _WEST}))

        def try_old_reference(ctx):
            assert west not in tool_content(ctx)
            return tool_step(("dialogue.read_fact", {"ref": west}))

        def ask(ctx):
            text = tool_content(ctx)
            assert "请先问清用户指的是哪一条" in text
            assert _EAST_DETAIL not in text and _WEST_DETAIL not in text
            return result_step("你指的是东楼还是西楼的校验台？")

        model._script.extend([
            # Saying multiple in a tool call cannot supply a missing user choice.
            tool_step(("dialogue.search_facts", {"query": "校验台", "multiple": True})),
            narrow, try_old_reference, ask,
        ])
        assert await deliver(system, api, cid, question, "choose-fact") == (
            "你指的是东楼还是西楼的校验台？")

        def read_selected(ctx):
            text = tool_content(ctx)
            assert west in text and east not in text and _WEST_DETAIL not in text
            assert "read_fact_for_evidence" in text and "ask_user_to_choose" not in text
            return tool_step(("dialogue.read_fact", {"ref": west}))

        def use_selected(ctx):
            text = tool_content(ctx)
            assert _WEST_DETAIL in text and _EAST_DETAIL not in text
            return result_step(_WEST_DETAIL)

        model._script.extend([
            tool_step(("dialogue.search_facts", {"query": "校验台"})), read_selected, use_selected,
        ])
        assert await deliver(system, api, cid, f"我指的是《{_WEST}》。", "clarified-fact") == _WEST_DETAIL


async def test_explicit_comparison_can_read_both_owned_records(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid, (east, west) = await seed(api)

        def compare(ctx):
            text = tool_content(ctx)
            assert east in text and west in text and "ask_user_to_choose" not in text
            assert _EAST_DETAIL not in text and _WEST_DETAIL not in text
            return tool_step(("dialogue.read_fact", {"ref": east}), ("dialogue.read_fact", {"ref": west}))

        def answer(ctx):
            assert all(detail in tool_content(ctx) for detail in (_EAST_DETAIL, _WEST_DETAIL))
            return result_step(f"{_EAST_DETAIL} 和 {_WEST_DETAIL}")

        model._script.extend([
            tool_step(("dialogue.search_facts", {"query": "校验台", "multiple": True})), compare, answer,
        ])
        assert await deliver(system, api, cid, "对比两条校验台记录，各自有什么编号？", "compare-facts") == (
            f"{_EAST_DETAIL} 和 {_WEST_DETAIL}")
