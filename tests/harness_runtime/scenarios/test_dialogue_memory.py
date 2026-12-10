"""Model-turn preference candidates through normal authenticated dialogue endpoints."""
import pytest

from harness.contracts import TaskStatus, Usage
from harness.runtime.messages import ToolCallPart
from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.runtime.models.base import build_step
from ..unit.test_repositories import repos
from .test_dialogue import clients, context_part, page, send
from .test_dialogue_personal import new
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio


def model_proposal(summary, current, earlier=None, *, offered=True):
    def respond(ctx):
        submission = next(tool for tool in ctx.tool_specs if tool.name == "submit_result")
        assert ("personal_preference" in submission.input_schema["properties"]) is offered
        evidence = [{"origin": "current", "text": current}]
        if earlier:
            evidence.append({"origin": "earlier", "text": earlier})
        return build_step(model="synthetic", protocol="scripted", text="", usage=Usage(),
            calls=[ToolCallPart(id="example-submit", name="submit_result",
                args={"summary": "收到。我可以按这个方式回答。",
                      "personal_preference": {"summary": summary, "evidence": evidence}})])
    return respond


async def test_actual_model_candidates_edit_confirm_context_forget(repos, tmp_path):
    ordinary_earlier = "把这个答复压成三点，开头先给结论"
    ordinary_current = "请把这份新说明也整理成三点，第一点先告诉我结论"
    ordinary_preference = "偏好先给明确结论，再用三条简明要点组织说明"
    dara_current = "我的固定格式是用编号区分问题"
    dara_preference = "回答多项问题时，偏好为每个问题编号"
    edited_body = "请先给出云杉色的合成示例"
    full_edited_body = edited_body + "\n" + "用于核对长正文逐字保留的合成段落。\n" * 95 + "全文结束"
    fabricated = "模型编造：给每一个场景写钴色标题"
    disabled = "以后请记住合成纸风车"
    model = ScriptedModelAdapter([
        model_proposal(ordinary_preference, ordinary_earlier),
        model_proposal(ordinary_preference, ordinary_current, ordinary_earlier),
        model_proposal(dara_preference, dara_current),
        model_proposal(fabricated, fabricated),
        model_proposal("不能使用另一会话中的说法", "这次只要给一个例子", ordinary_earlier),
        model_proposal("模拟关闭开关后返回的内容", disabled, offered=False),
    ])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, other):
        ordinary = await new(api)
        dara = (await response_json(api.get("/conversations/dara")))["id"]

        async def chat(account, cid, text, key):
            await response_json(send(account, cid, text, key))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED

        await chat(api, ordinary, ordinary_earlier, "ordinary-one-off")
        assert (await response_json(api.get("/me/memory")))["candidates"] == []
        await chat(api, ordinary, ordinary_current, "ordinary-implicit-candidate")
        await chat(api, dara, "请调整一下这段话。" + dara_current + "。先演示给我看。", "dara-explicit-candidate")
        await chat(api, dara, "先解释一下这个问题", "invented-evidence")
        await chat(api, dara, "这次只要给一个例子", "cross-conversation-evidence")
        await response_json(api.patch("/me", json={"use_memory": False}))
        await chat(api, ordinary, disabled, "off")
        await response_json(api.patch("/me", json={"use_memory": True}))
        view = await response_json(api.get("/me/memory"))
        assert view["confirmed"] == []
        assert {row["summary"] for row in view["candidates"]} == {ordinary_preference, dara_preference}
        assert all(row.get("updated_at") for row in view["candidates"])
        assert all("text" not in row for row in view["candidates"])
        projected = await response_json(api.get("/me/memory?include_text=true"))
        assert {row["text"] for row in projected["candidates"]} == {ordinary_preference, dara_preference}
        observation, = [row for row in projected["candidates"] if row["summary"] == ordinary_preference]
        assert observation["observations"] == [
            {"origin": "current", "text": ordinary_current}, {"origin": "earlier", "text": ordinary_earlier}]
        assert (await response_json(peer.get("/me/memory")))["candidates"] == []
        assert (await response_json(peer.get("/me/memory?include_text=true")))["candidates"] == []
        assert (await response_json(other.get("/me/memory")))["candidates"] == []
        raw = next(row for row in view["candidates"] if row["summary"] == ordinary_preference)
        path = f"/memories/{raw['id']}"
        original = await response_json(api.get(path))
        assert original["text"] == ordinary_preference

        def with_preference(expected):
            def respond(ctx):
                first = ctx.messages[1]["content"]
                supplied = str(context_part(ctx)["preferences"])
                system = str([message for message in ctx.messages if message["role"] == "system"])
                assert edited_body not in first and edited_body not in system
                assert (edited_body in supplied) is expected
                assert dara_preference not in supplied and ordinary_preference not in supplied
                assert all(source not in supplied for source in (ordinary_earlier, ordinary_current, dara_current))
                return result_step("对话合成回复")
            return respond

        revision = {"summary": "合成示例用色", "text": full_edited_body, "tags": original["record"]["tags"]}
        assert (await peer.post(path + "/revise", json=revision)).status_code == 404
        edited = await response_json(api.post(path + "/revise", json=revision))
        pending_path = f"/memories/{edited['id']}"
        assert edited["status"] == "candidate"
        assert (await api.post(path + "/confirm")).status_code == 409
        assert (await peer.post(pending_path + "/confirm")).status_code == 404
        pending_view = await response_json(api.get("/me/memory"))
        assert pending_view["confirmed"] == []
        assert {row["summary"] for row in pending_view["candidates"]} == {"合成示例用色", dara_preference}
        model._script.append(with_preference(False))
        await chat(api, dara, "待确认时按普通方式回答。", "pending")

        confirmed = await response_json(api.post(pending_path + "/confirm"))
        assert confirmed["status"] == "confirmed"
        confirmed_list = (await response_json(api.get("/me/memory?include_text=true")))["confirmed"]
        assert [(row["id"], row["summary"]) for row in confirmed_list] == [(confirmed["id"], "合成示例用色")]
        assert confirmed_list[0]["text"] == full_edited_body
        assert confirmed_list[0]["observations"] == observation["observations"]
        for cid in (ordinary, dara):
            model._script.append(with_preference(True))
            await chat(api, cid, "现在继续。", f"confirmed-{cid}")
        prior_page = await page(api, ordinary)
        model._script.append(with_preference(False))
        await chat(peer, await new(peer), "我是另一位用户。", "peer")
        await response_json(api.post(f"/memories/{confirmed['id']}/forget"))
        assert not (await response_json(api.get("/me/memory")))["confirmed"]
        invalidated = await page(api, ordinary, after=prior_page["after"])
        assert any(row["id"] == prior_page["items"][-1]["id"] and row["status"] == "unavailable"
                   for row in invalidated["items"])
        model._script.append(with_preference(False))
        await chat(api, dara, "忘记后继续。", "forgotten")
        remaining, = (await response_json(api.get("/me/memory")))["candidates"]
        await response_json(api.post(f"/conversations/{dara}/clear"))
        assert not (await response_json(api.get("/me/memory?include_text=true")))["candidates"]
        assert (await api.post(f"/memories/{remaining['id']}/confirm")).status_code == 404
