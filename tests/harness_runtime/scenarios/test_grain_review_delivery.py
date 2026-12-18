"""Check grain review across normal HTML, device exports and historical access."""
from hashlib import sha256

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.personal.memory_lookup import memory_coordinates
from harness.results.checkers.analysis_evidence import AnalysisEvidence
from harness.runtime.models import ScriptedModelAdapter, tool_step

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs
from .test_dialogue import clients, response_json, send
from .test_dialogue_join_grain import CHECKS, CORRECTED, JOIN, ORDERS, answer, query
from .test_h3b1_workspace import _paired_conversation
from .test_p4a_device_export import EXPORTS, _approved, _auth, _post, _prepare, _target
from .test_w5_da1_analysis import published_archive, rendered_ref
from .test_w6_s4b_memory import result, write


pytestmark = pytest.mark.asyncio


async def test_original_project_preserves_review_by_delivery_surface(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = build_system(
        HarnessConfig(artifact_root=tmp_path / "artifacts", data_version_root=tmp_path / "versions"),
        model, repos=repos, clock=Clock(), policy_spec={
            "features": {ACTOR.scope_id: {"main_memory_lookup": True, "local_devices": True, "device_export": True}},
            "users": {ACTOR.scope_id: {role: {"paths": [str(tmp_path)]} for role in ("main", "proactive")}},
        },
    )
    async with system.lifespan(), clients(system) as (api, peer, _):
        project, cid, device, binding = await _paired_conversation(api)
        published = {}
        for alias, content in (("orders", ORDERS), ("delivery_checks", CHECKS)):
            target = f"/foreground/projects/{project}/uploads"
            upload = await response_json(api.post(target, params={"filename": f"{alias}.csv"},
                headers={"Idempotency-Key": alias}, content=content))
            published[alias] = upload["source_id"]
        paths = {row["id"]: row["path"] for row in (await response_json(api.get(f"/projects/{project}/sources")))["items"]}

        async def exercise(label, sql, *, risk, chart=False, report=False):
            def chart_step(ctx):
                return tool_step(("charts.render", {
                    "query_ref": query_refs(ctx)[-1], "title": "签收金额", "chart_type": "bar",
                }))

            def report_step(ctx):
                return tool_step(("reports.render", {
                    "title": "签收简报", "sections": [{"type": "table", "query_ref": query_refs(ctx)[-1]}],
                }))

            def finish(ctx):
                step = result(ctx, "recompute")
                if chart:
                    step.candidate.artifact_refs["chart"] = rendered_ref(ctx, "chart")
                if report:
                    step.candidate.artifact_refs["report"] = rendered_ref(ctx, "report")
                return step

            starts = [tool_step(("data.connect", {"path": paths[source_id], "name": alias}))
                      for alias, source_id in published.items()]
            rendering = [chart_step] if chart else [report_step] if report else []
            # The chart-only arm has no number in the answer. Only the
            # explicit chart, rather than report_numbers, can flag this turn.
            body = (lambda ctx: write("已形成分析。")) if chart and risk else answer("303.90" if risk else "215.65", "gross")
            model._script.extend([*starts, query(sql), *rendering, body, finish])
            admitted = await response_json(send(api, cid, "核对签收金额", label, mode="analysis",
                                                source_ids=list(published.values())))
            finished = await system.worker().run_once()
            assert finished.task_id == admitted["task_id"] and finished.status == "succeeded", finished.error
            task = await system.tasks.get(ACTOR.scope_id, finished.task_id)
            proof = (await repos.verifications.list_for_task(task.id))[-1]
            checks = {check.id: check.evidence_refs for check in proof.checks}
            assert proof.status == "passed"
            assert ("join_grain_review" in checks) is risk
            reply_path = f"/conversations/{cid}/messages/{admitted['reply_id']}"
            listing = await response_json(api.get(reply_path + "/artifacts"))
            if rendering:
                kind = "chart" if chart else "report"
                output, = [item for item in listing["items"] if item["kind"] == kind]
                raw = await system.artifacts.read(output["id"], ACTOR)
                assert "sha256:" + sha256(raw.content).hexdigest() == output["verified_html_hash"]
                assert checks["join_grain_outputs"] == ([output["id"]] if risk else [])
                assert bool(output.get("grain_review_required")) is risk
                view = await api.get(output["url"])
                assert view.status_code == (400 if risk else 200), view.text[:500]
                if risk:
                    assert "口径待核" in view.text
                else:
                    assert view.content == raw.content
                assert (await peer.get(output["url"])).status_code == 404
                assert (await system.artifacts.read(output["id"], ACTOR)).content == raw.content

            archive_ref, archived = await published_archive(api, task.id)
            identity, _ = memory_coordinates(archive_ref)
            original_memory = await repos.memories.get(ACTOR.scope_id, identity)
            assert bool(await system.main_memories.visible(task, original_memory, None)) is not risk
            assert archived["queries"]

            sources = await response_json(api.get(reply_path + "/device-export-sources"))
            offers = {option["artifact_id"]: option for option in sources["items"]}
            prepare = await _prepare(api, device, _target(cid, admitted, finished.result_ref, binding), key=label + "-txt")
            await _approved(api, device, prepare)
            message = await _post(api, device, "content", prepare)
            assert message.status_code == 200
            assert ("口径待核" in message.text) is risk
            assert finished.result_ref in offers
            assert "口径待核" not in (await system.artifacts.read(finished.result_ref, ACTOR)).content.decode()

            reader = AnalysisEvidence(task, system.artifacts, repos.artifacts, await repos.actions.list_for_task(task.id))
            query_ref, = query_refs(model.calls[-1])
            csv_ref = (await reader.table(query_ref)).record.csv_ref
            if not chart or not risk:
                assert (csv_ref in offers) is not risk
                if risk:
                    refused = await api.post(EXPORTS + "/prepare",
                        headers=_auth(device) | {"Idempotency-Key": label + "-csv"},
                        json=_target(cid, admitted, csv_ref, binding))
                    assert refused.status_code == 404 and "口径待核" in refused.text
                else:
                    csv = await _prepare(api, device, _target(cid, admitted, csv_ref, binding), key=label + "-csv")
                    await _approved(api, device, csv)
                    download = await _post(api, device, "content", csv)
                    assert download.content == (await system.artifacts.read(csv_ref, ACTOR)).content

        await exercise("flagged-chart", JOIN, risk=True, chart=True)
        await exercise("flagged-report", JOIN, risk=True, report=True)
        await exercise("corrected", CORRECTED, risk=False, chart=True)
