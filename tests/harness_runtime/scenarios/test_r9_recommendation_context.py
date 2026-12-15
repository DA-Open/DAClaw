"""Use actual dialogue tool receipts for recommendation evidence scope."""

from datetime import timedelta
import json

import pytest

from harness.personal.recommendations import choice_guidance
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..fakes import Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_private_fact_selection import deliver, tool_content
from .test_r5_private_fact_content import conversation, fact
from .test_w6_s4b_memory import setup


def latest(context):
    content = next(message["content"] for message in reversed(context.messages) if message["role"] == "tool")
    return json.loads(content.splitlines()[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("topical_lookup", ["empty", "ambiguous", "readable"])
async def test_recent_fallback_scope_follows_the_fact_into_the_body_receipt(repos, tmp_path, topical_lookup):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await conversation(api)
        owner = await fact(api, "Studio lamp", "I bookmarked a blue lamp during planning.")
        await fact(api, "Studio shade", "I removed a green shade from my own list.")
        prompt = ("Review a few recent saved records for context. Recommend a studio light for Sam; "
                  "my budget is $40, and I have no information about Sam's preferred color.")
        query = {"query": "kiln", "multiple": True, "recent": True}

        def refine(context):
            assert any(row["ref"] == owner and row["scope"] == "recent_context_only" for row in latest(context))
            args = {"query": "pressure gauge" if topical_lookup == "empty" else "studio",
                    "multiple": topical_lookup == "readable"}
            return tool_step(("dialogue.search_facts", args))

        def read(context):
            rows = latest(context)
            if topical_lookup == "empty":
                assert not rows
            elif topical_lookup == "ambiguous":
                assert rows and all(row["next"] == "ask_user_to_choose" for row in rows)
            else:
                assert any(row["ref"] == owner for row in rows)
            return tool_step(("dialogue.read_fact", {"ref": owner}))

        def finish(context):
            receipt = latest(context)
            assert receipt["text"] == "I bookmarked a blue lamp during planning."
            assert receipt["evidence"] == "confirmed_fact"
            assert receipt.get("scope") == (None if topical_lookup == "readable" else "recent_context_only")
            return result_step("Choose an adjustable light under $40; pick a color only if Sam confirms one.")

        model._script.extend([tool_step(("dialogue.search_facts", query)), refine, read, finish])
        assert "under $40" in await deliver(system, api, cid, prompt, f"r9-scope-{topical_lookup}")
        assert len(model.calls) == 4


@pytest.mark.asyncio
async def test_expired_fact_reference_does_not_disclose_evidence(repos, tmp_path):
    clock = Clock()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await conversation(api)
        expiry = (clock() + timedelta(seconds=2)).isoformat()
        row = (await api.post("/memories", json={"kind": "fact", "summary": "Temporary workshop booking",
                              "text": "EXPIRING-ONLY-ROOM", "expires_at": expiry})).raise_for_status().json()
        ref = f"memory:{row['id']}@{row['version']}"

        clock.advance(3)

        def finish(context):
            receipt = tool_content(context)
            assert "原文已清除、版本已更新或无权读取" in receipt and "EXPIRING-ONLY-ROOM" not in receipt
            return result_step("I could not verify a current room booking.")

        model._script.extend([tool_step(("dialogue.read_fact", {"ref": ref})), finish])
        prompt = "Check a few recent saved records for context and recommend a workshop venue."
        assert await deliver(system, api, cid, prompt, "r9-expired-recent") == "I could not verify a current room booking."


def test_choice_guidance_distinguishes_roles_scope_and_feedback():
    guide = choice_guidance("Recommend a studio light for Sam within my budget.")
    assert "requester's budget" in guide and "recipient's preferences" in guide
    assert "recent_context_only" in guide and "feedback to its original choice" in guide
    assert not choice_guidance("Recommend a light without my memory.")
