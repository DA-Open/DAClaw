"""Actual workflow worker context with typed, per-account display preferences."""
from datetime import timedelta

import pytest

from harness.contracts import TaskStatus, utcnow
from harness.dialogue import ANALYSIS
from scripts.harness.local_table_overview import LocalTableOverview

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio


class InspectingOverview(LocalTableOverview):
    def __init__(self):
        super().__init__(ACTOR.scope_id)
        self.briefs = {}

    async def next_step(self, context, *, max_output_tokens=None):
        task = await self.system.repos.tasks.get(self.scope_id, context.task_id)
        if task.capability_ref == ANALYSIS:
            self.briefs.setdefault(task.id, context.messages[1]["content"])
        return await super().next_step(context, max_output_tokens=max_output_tokens)


async def test_actual_report_uses_only_owner_display_versions_and_expiry(repos, tmp_path):
    clock = Clock(utcnow())
    model = InspectingOverview()
    system = setup(tmp_path, repos, model, clock=clock)
    model.bind(system)
    async with system.lifespan(), clients(system) as (api, peer, _):
        async def preference(slot, text, **opts):
            return await response_json(api.post("/memories", json={
                "kind": "preference", "tags": ["display." + slot], "text": text, "summary": slot, **opts,
            }))

        await preference("language", "zh")
        await preference("language", "en", expires_at=(clock.now + timedelta(seconds=30)).isoformat())
        await preference("detail", "brief", pinned=True)
        await preference("presentation", "chart_and_table")

        async def analysis(client, label, language=None, *, goal="分析数量"):
            cid = (await response_json(client.post("/conversations", json={"title": label})))["id"]
            attachment = await response_json(client.post(f"/conversations/{cid}/attachments",
                headers={"Idempotency-Key": label + "-source", "Content-Type": "application/octet-stream"},
                params={"filename": "capacity.csv"}, content=b"region,quantity\nEast,2\nWest,7\nEast,11\n"))
            await response_json(client.post(f"/conversations/{cid}/data-workflows",
                headers={"Idempotency-Key": label}, json={
                    "transform": "整理这张表", "analysis": goal, "attachment_ids": [attachment["id"]],
                }))
            transformed = await system.worker().run_once()
            assert transformed.status == TaskStatus.SUCCEEDED, transformed.error
            await system.dialogue.workflows.advance_ready()
            finished = await system.worker().run_once()
            assert finished.status == TaskStatus.SUCCEEDED, finished.error
            brief = model.briefs[finished.task_id]
            if language:
                assert f"display.language: {language}" in brief
                assert "display.detail: brief" in brief
                assert "display.presentation: chart_and_table" in brief
                page = (await response_json(client.get(f"/conversations/{cid}/messages")))["items"]
                assistant = next(entry for entry in page if entry.get("task_id") == finished.task_id)
                outputs = (await response_json(client.get(f"/conversations/{cid}/messages/{assistant['id']}/artifacts")))["items"]
                report = next(row for row in outputs if row["kind"] == "report")
                html = (await client.get(report["url"])).text
                assert ("Key findings" if language == "en" else "主要结论") in html
                assert '<th>quantity total</th>' in html if language == "en" else '<th>quantity合计</th>' in html
            else:
                assert all(f"display.{slot}:" not in brief for slot in ("language", "detail", "presentation"))

        await analysis(api, "active-pref", "en")
        await analysis(peer, "no-other-pref")
        await analysis(api, "no-memory", goal="本次不要使用个人偏好，分析数量。")
        clock.advance(31)
        await analysis(api, "expired-fallback", "zh")
        await response_json(api.patch("/me", json={"use_memory": False}))
        await analysis(api, "settings-disabled")
