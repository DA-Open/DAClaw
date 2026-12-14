"""Scoped subject searches and explicit contextual recovery in the real Worker."""
import json

import pytest

from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_private_fact_selection import deliver, tool_content
from .test_r5_private_fact_content import conversation, fact
from .test_w6_s4b_memory import setup


pytestmark = pytest.mark.asyncio


async def test_named_beneficiary_requires_evidence_about_that_subject(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        cid = await conversation(api)
        await conversation(peer)
        allowed = await fact(api, "Sunday field trip", "Ann asked for decaf coffee at the field trip.")
        unrelated = await fact(api, "Coffee notes", "Joann asked for espresso at the field trip.")
        foreign = await fact(peer, "Ann Coffee", "Ann prefers the confidential peer batch.")

        def read(ctx):
            result = tool_content(ctx)
            row, = json.loads(result.splitlines()[1])
            assert row["ref"] == allowed
            assert all(value not in result for value in (unrelated, foreign, "decaf"))
            return tool_step(("dialogue.read_fact", {"ref": allowed}))

        def answer(ctx):
            assert "Ann asked for decaf coffee" in tool_content(ctx)
            assert "batch" not in tool_content(ctx) and "espresso" not in tool_content(ctx)
            return result_step("Choose decaf for Ann.")

        model._script.extend([
            tool_step(("dialogue.search_facts", {"query": "coffee", "subject": "Ann", "multiple": True})),
            read, answer,
        ])
        assert await deliver(system, api, cid, "What coffee should I bring for Ann? Review a few saved records.",
                             "subject-correct") == "Choose decaf for Ann."


async def test_scoped_sequence_prefers_exact_step_and_never_crosses_source(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await conversation(api)
        right = await fact(api, "Route sx-301 step 12", "The control handle was released.")
        different_step = await fact(api, "Route sx-301 step 120", "The handle was reserved for maintenance.")
        wrong_route = await fact(api, "Route sx-302 step 12", "The control handle was locked.")

        def read(ctx):
            rows = json.loads(tool_content(ctx).splitlines()[1])
            assert [row["ref"] for row in rows] == [right, different_step]
            assert wrong_route not in tool_content(ctx)
            return tool_step(("dialogue.read_fact", {"ref": rows[0]["ref"]}))

        def answer(ctx):
            assert "handle was released" in tool_content(ctx)
            assert "handle was locked" not in tool_content(ctx)
            return result_step("The handle was released.")

        model._script.extend([tool_step(("dialogue.search_facts", {"query": "step 12", "subject": "sx-301",
                                                                  "multiple": True})), read, answer])
        assert await deliver(system, api, cid, "Review several relevant saved records for route sx-301.",
                             "same-route") == "The handle was released."


@pytest.mark.parametrize(("prompt", "subject", "allowed"), [
    ("Please review a few recent saved records for context and recommend a plan.", None, True),
    ("Do not review a few recent saved records for context. Recommend a plan.", None, False),
    ("Please recommend a plan using only what you can verify for Ann.", None, False),
    ("Please review a few recent saved records for Ann.", "Ann", False),
])
async def test_recent_context_requires_explicit_per_scope_permission(repos, tmp_path, prompt, subject, allowed):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        cid = await conversation(api)
        await conversation(peer)
        refs = [await fact(api, f"Outing record {i}", "Park visit was tied to the accessible north entrance.")
                for i in range(4)]
        foreign = await fact(peer, "Confidential log", "Private foreign item.")

        def answer(ctx):
            catalog = tool_content(ctx)
            rows = json.loads(catalog.splitlines()[1])
            if allowed:
                assert len(rows) == 3 and {row["ref"] for row in rows} <= set(refs)
                assert all(row["scope"] == "recent_context_only" for row in rows)
            else:
                assert rows == []
            assert foreign not in catalog and "accessible" not in catalog
            return result_step("I can describe the available options.")

        query = {"query": "replacement filter", "multiple": True, "recent": True}
        if subject:
            query["subject"] = subject
        model._script.extend([tool_step(("dialogue.search_facts", query)), answer])
        await deliver(system, api, cid, prompt, "recent-authorized")
