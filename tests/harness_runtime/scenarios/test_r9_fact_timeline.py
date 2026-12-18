"""Public dialogue checks for time-scoped fact lookup and its authorization boundary."""

import json

import pytest

from harness.contracts import MemoryKind, MemoryStatus, TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.tools.connectors.dialogue_evidence import _requested_fact_days

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup


EARLY = "2023-08-17"
LATE = "2024-09-04"


async def save_fact(system, clock, title, body, *, status=MemoryStatus.CONFIRMED):
    clock.advance(60)
    return await system.memory.remember(ACTOR.scope_id, ACTOR.actor_id, MemoryKind.FACT, body,
                                        status=status, summary=title, tags=[], source_ref=f"user:{ACTOR.actor_id}",
                                        subject_ref=None, expires_at=None)


def _tool_payload(context):
    text = next(message["content"] for message in reversed(context.messages) if message["role"] == "tool")
    return json.loads(text.splitlines()[1])


@pytest.mark.asyncio
async def test_fact_catalog_recovers_explicit_days_beyond_recent_index_window(repos, tmp_path):
    clock = Clock()
    scripted = ScriptedModelAdapter()
    system = setup(tmp_path, repos, scripted, clock=clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        late = await save_fact(system, clock, "Condenser inspection 2024年9月4日", "Recorded 2024-09-04: bracket K2.")
        early = await save_fact(system, clock, "Condenser inspection 2023-08-17", "Recorded 2023-08-17: bracket T7.")
        for number in range(80):
            await save_fact(system, clock, f"Condenser check {number}", "No dated inspection evidence.")
        await save_fact(system, clock, "Condenser inspection 2023-08-17 (unconfirmed)", "POISON", status=MemoryStatus.CANDIDATE)
        expected = [f"memory:{record.id}@{record.version}" for record in (early, late)]

        def read_first(context):
            catalog = _tool_payload(context)
            assert [row["ref"] for row in catalog] == expected
            assert "bracket T7" not in str(context.messages) and "POISON" not in str(context.messages)
            return tool_step(("dialogue.read_fact", {"ref": catalog[0]["ref"]}))

        def read_other(context):
            assert _tool_payload(context)["text"] == "Recorded 2023-08-17: bracket T7."
            return tool_step(("dialogue.read_fact", {"ref": expected[1]}))

        def answer(context):
            assert _tool_payload(context)["text"] == "Recorded 2024-09-04: bracket K2."
            return result_step("先是 T7，后是 K2。")

        scripted._script.extend([tool_step(("dialogue.search_facts", {"query": "condenser", "multiple": True})),
                                 read_first, read_other, answer])
        await response_json(send(api, cid, f"Compare my condenser inspections on {EARLY} and {LATE}, in time order.",
                                 "did-not-follow-storage-order"))
        report = await system.worker().run_once()
        assert report.status is TaskStatus.SUCCEEDED, report.error


@pytest.mark.asyncio
async def test_sparse_catalog_can_find_the_requested_day_in_authorized_original(repos, tmp_path):
    clock = Clock()
    scripted = ScriptedModelAdapter()
    system = setup(tmp_path, repos, scripted, clock=clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        original = "过滤泵在 2025-02-18 检查后换成定位销 P4。"
        record = await save_fact(system, clock, "旧存档", original)
        await save_fact(system, clock, "另一条存档", "过滤泵在 2025-02-19 例行停机。")

        def read_match(context):
            item, = _tool_payload(context)
            assert item["ref"] == f"memory:{record.id}@{record.version}"
            assert "定位销 P4" not in str(context.messages)
            return tool_step(("dialogue.read_fact", {"ref": item["ref"]}))

        def answer(context):
            assert _tool_payload(context)["text"] == original
            return result_step("当天记录是定位销 P4。")

        scripted._script.extend([tool_step(("dialogue.search_facts", {"query": "过滤泵"})), read_match, answer])
        await response_json(send(api, cid, "查一下2025年2月18日当天的过滤泵记录。", "dated-body"))
        report = await system.worker().run_once()
        assert report.status is TaskStatus.SUCCEEDED, report.error


@pytest.mark.parametrize(("current", "query"), [
    ("Find the inspection", "pump 2025-02-18"),
    ("Find inspections before 2025-02-18", "pump 2025-02-18"),
    ("Find the inspection on 2025-02-30", "pump 2025-02-30"),
])
def test_model_proposed_dates_ranges_and_invalid_days_do_not_activate_exact_filter(current, query):
    assert not _requested_fact_days(current, query, False)
