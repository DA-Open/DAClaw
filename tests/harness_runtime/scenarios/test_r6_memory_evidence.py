"""Ordinary Worker regressions for scoped, current private evidence."""
from datetime import timedelta
import json

import pytest

from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..fakes import Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, context_part, send
from .test_r5_private_fact_content import conversation, fact
from .test_private_fact_selection import deliver, tool_content
from .test_w6_s4b_memory import setup


pytestmark = pytest.mark.asyncio


async def test_private_synthesis_merges_partial_metadata_with_stronger_body_match(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        cid = await conversation(api)
        await conversation(peer)
        weak = await fact(api, "Packing checklist", "Keep the labels dry.")
        relevant = await fact(api, "Workshop conversation", "For packing ceramics, prefer a sturdy returnable crate.")
        foreign = await fact(peer, "Packing ceramics", "peer-only-code")
        false_substring = await fact(api, "Unrelated", "A decorative wallpaper features repacking and a ceramicist.")

        def select(ctx):
            rows = json.loads(tool_content(ctx).splitlines()[1])
            assert [row["ref"] for row in rows][:2] == [relevant, weak]
            assert foreign not in tool_content(ctx) and false_substring not in tool_content(ctx)
            assert "returnable crate" not in tool_content(ctx)
            return tool_step(("dialogue.read_fact", {"ref": relevant}))

        def answer(ctx):
            assert "sturdy returnable crate" in tool_content(ctx) and "peer-only-code" not in tool_content(ctx)
            return result_step("Pack ceramics in a sturdy returnable crate.")

        model._script.extend([
            tool_step(("dialogue.search_facts", {"query": "what is my packing ceramics", "multiple": True})),
            select, answer,
        ])
        assert await deliver(system, api, cid, "Check several relevant saved records for packing ceramics.",
                             "r6-merge") == "Pack ceramics in a sturdy returnable crate."


async def test_opt_out_blocks_fact_catalog_and_known_version_read(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await conversation(api)
        ref = await fact(api, "Badge supplies", "Private batch D579.")

        def answer(ctx):
            assert tool_content(ctx).count("本轮未允许使用个人记忆") == 2
            assert "D579" not in tool_content(ctx)
            return result_step("Please supply any constraints here.")

        model._script.extend([tool_step(("dialogue.search_facts", {"query": "badge"}),
                                        ("dialogue.read_fact", {"ref": ref})), answer])
        await deliver(system, api, cid, "Do not read my saved memories. Which badge should I use?", "r6-opt-out")


async def test_older_indexed_source_is_found_beyond_recent_body_window(repos, tmp_path):
    model = ScriptedModelAdapter()
    clock = Clock()
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await conversation(api)
        old = (await api.post("/memories", json={"kind": "fact", "summary": "Inspection note",
                    "text": "The original material is copper.", "tags": ["pipes"]})).raise_for_status().json()
        for ordinal in range(65):
            clock.advance(1)
            await fact(api, f"Filler row {ordinal}", "Unrelated to the inspection.")

        def read(ctx):
            record, = json.loads(tool_content(ctx).splitlines()[1])
            assert record["ref"] == f"memory:{old['id']}@{old['version']}"
            return tool_step(("dialogue.read_fact", {"ref": record["ref"]}))

        def answer(ctx):
            assert "original material is copper" in tool_content(ctx)
            return result_step("Use copper.")

        model._script.extend([tool_step(("dialogue.search_facts", {"query": "pipe"})), read, answer])
        assert await deliver(system, api, cid, "What material was the pipe?", "r6-old-index") == "Use copper."


async def test_fact_page_preserves_long_utf8_text_and_rechecks_revocation(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    text = "锚点📚\n" * 700 + "证据尾部"
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await conversation(api)
        ref = await fact(api, "设备日志", text)
        next_page = None

        def first(ctx):
            nonlocal next_page
            first_page = json.loads(tool_content(ctx).splitlines()[1])
            next_page = first_page["next_offset"]
            assert next_page == len(first_page["text"]) and next_page < len(text)
            assert first_page["record_updated_at"]
            return tool_step(("dialogue.read_fact", {"ref": ref, "offset": next_page}))

        def second(ctx):
            pages = [json.loads(message["content"].splitlines()[1]) for message in ctx.messages if message["role"] == "tool"]
            assert "".join(page["text"] for page in pages) == text
            assert pages[-1]["next_offset"] is None
            return result_step("已核对日志。")

        model._script.extend([tool_step(("dialogue.read_fact", {"ref": ref})), first, second])
        assert await deliver(system, api, cid, "请读设备日志。", "r6-long") == "已核对日志。"
        (await api.post(f"/memories/{ref.split(':')[1].split('@')[0]}/forget")).raise_for_status()

        def denied(ctx):
            assert "证据尾部" not in tool_content(ctx)
            return result_step("日志已不可用。")

        model._script.extend([tool_step(("dialogue.read_fact", {"ref": ref, "offset": next_page})), denied])
        assert await deliver(system, api, await conversation(api), "请读设备日志。", "r6-revoked") == "日志已不可用。"


async def test_confirmed_advice_correction_outranks_old_high_overlap_then_revokes(repos, tmp_path):
    model = ScriptedModelAdapter()
    clock = Clock()
    system = setup(tmp_path, repos, model, clock=clock)
    question = "如何安排展览参观路线？"
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await conversation(api)
        older = (await api.post("/memories", json={"kind": "preference", "summary": question,
                    "text": "展览参观可以考虑公交。", "tags": ["advice.context"]})).raise_for_status().json()
        clock.advance(timedelta(days=2).total_seconds())
        model._script.append(result_step("收到。"))
        (await send(api, cid, "以后推荐展览不要坐公交，优先考虑地铁直达", "r6-feedback")).raise_for_status()
        await system.worker().run_once()
        pending, = (await api.get("/me/memory?include_text=true")).raise_for_status().json()["candidates"]

        def inspect(expected, *, correction=False):
            def answer(ctx):
                rows = context_part(ctx)["preferences"]
                assert [row["ref"].split(":")[1].split("@")[0] for row in rows] == expected
                if correction:
                    assert "不要坐公交" in rows[0]["text"] and "地铁直达" in rows[0]["text"]
                    assert rows[0]["record_updated_at"] > rows[1]["record_updated_at"]
                return result_step("已核对路线偏好。")
            return answer

        model._script.append(inspect([older["id"]]))
        await deliver(system, api, await conversation(api), question, "r6-before-confirm")
        newest = (await api.post(f"/memories/{pending['id']}/confirm")).raise_for_status().json()
        model._script.append(inspect([newest["id"], older["id"]], correction=True))
        await deliver(system, api, await conversation(api), question, "r6-after-confirm")
        (await api.post(f"/memories/{newest['id']}/forget")).raise_for_status()
        model._script.append(inspect([older["id"]]))
        await deliver(system, api, await conversation(api), question, "r6-after-revoke")
