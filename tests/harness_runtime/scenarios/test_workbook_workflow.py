"""Use explicit visible worksheet bindings through both project workflow entry points."""
from hashlib import sha256
from io import BytesIO
import json
import re

import pytest
from openpyxl import Workbook
from pyarrow.parquet import read_table

from harness.context.resume import CheckpointReadGuard, CheckpointUnreadable
from harness.contracts import Checkpoint, TaskStatus, ToolCall, ToolStatus
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.tools.connectors import data_profile
from harness.tools.gateway import READ_TOOLS

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_b1c_read_authorization import _claim
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write
from .test_w7_data_transform import submit


pytestmark = pytest.mark.asyncio
TITLES = {"orders": "原始订单", "refunds": "退款", "adjustments": "期末抵扣"}
SECRETS = ("hidden_fixture", "deep_hidden_fixture", "hidden_field", "legacy_private_value")
PERIOD = "2037-04"


def workbook(*, blank_cover=True):
    book = Workbook()
    book.active.title = "空封面"
    if not blank_cover:
        book.active.append(["note"])
        book.active.append(["合成封面，数值在各业务表。"])
    for name, field, amount in (("orders", "gross", 67), ("refunds", "refund", 9), ("adjustments", "credit", 5)):
        tab = book.create_sheet(TITLES[name])
        tab.append(["item", field])
        tab.append(["A", amount])
    hidden = book.create_sheet(SECRETS[0])
    hidden.append([SECRETS[2]])
    hidden.append([SECRETS[3]])
    hidden.sheet_state = "hidden"
    very_hidden = book.create_sheet(SECRETS[1])
    very_hidden.append([SECRETS[2]])
    very_hidden.append([SECRETS[3]])
    very_hidden.sheet_state = "veryHidden"
    binary = BytesIO()
    book.save(binary)
    return binary.getvalue()


def pipeline(path, name):
    return {"sources": dict.fromkeys(TITLES, path), "worksheets": TITLES,
            "models": [{"name": name, "layer": "fct",
                        "sql": "SELECT gross - refund - credit AS net FROM source('orders') "
                               "JOIN source('refunds') USING(item) JOIN source('adjustments') USING(item)"}],
            "output_model": name}


async def test_default_data_expert_and_reanalysis_use_explicit_visible_workbook_sheets(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    binary = workbook()
    async with system.lifespan(), clients(system) as (api, peer, _):
        project = (await response_json(api.post("/projects", json={"name": "合成多工作表整理"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        upload = await response_json(api.post(f"/foreground/projects/{project}/uploads", content=binary,
            params={"filename": "workbook.xlsx"}, headers={"Idempotency-Key": "upload-workbook"}))
        source_id = upload["source_id"]
        [source] = (await response_json(api.get(f"/projects/{project}/sources")))["items"]
        base = f"/conversations/{cid}/data-workflows"
        expected = {source_id: upload["revision"]}

        async def run_steps(flow, name, *, reject_hidden=False, blank_cover=True):
            steps = [tool_step(("data.profile", {"path": source["path"]}))]

            def choose(context):
                text = "\n".join(tool_texts(context))
                assert all(title in text for title in [*TITLES.values(), "空封面"])
                assert ("unavailable" in text) is blank_cover and all(secret not in text for secret in SECRETS)
                transform = pipeline(source["path"], name)
                if reject_hidden:
                    transform["worksheets"] = TITLES | {"orders": SECRETS[1]}
                return tool_step(("de.run_pipeline", transform))

            steps.append(choose)
            if reject_hidden:
                def retry(context):
                    assert "worksheet is unavailable" in tool_texts(context)[-1]
                    return tool_step(("de.run_pipeline", pipeline(source["path"], name)))

                steps.append(retry)
            model._script.extend([*steps, submit])
            transformed = await system.worker().run_once()
            assert transformed.task_id == flow["transform_task_id"] and transformed.status is TaskStatus.SUCCEEDED, transformed.error
            manifest = json.loads((await system.artifacts.read(transformed.result_ref, ACTOR)).content)
            assert manifest["pipeline"]["worksheets"] == TITLES
            assert len(manifest["lineage"]["input_versions"]) == 1
            assert next(iter(manifest["lineage"]["input_versions"].values()))["sha256"] == sha256(binary).hexdigest()
            assert set(manifest["output"]["source_samples"]) == set(TITLES)
            profile_action, = [action for action in await repos.actions.list_for_task(transformed.task_id)
                               if action.tool == "data.profile"]
            profile_result = json.loads((await system.artifacts.read(profile_action.result_ref, ACTOR)).content)
            profile = profile_result["data"]["profile"]
            assert profile["worksheet_visibility"] == data_profile.WORKSHEET_VISIBILITY
            expected_titles = set(TITLES.values())
            if not blank_cover:
                expected_titles.add("空封面")
            assert set(table["table"] for table in profile["tables"]) == expected_titles
            assert all(secret not in json.dumps(profile, ensure_ascii=False) for secret in SECRETS)

            await system.dialogue.workflows.advance_ready()
            continued = await response_json(api.get(f"{base}/{flow['id']}"))
            event = await repos.subscriptions.event(ACTOR.scope_id, continued["version_event"])
            assert read_table(event.payload["version_path"]).to_pylist() == [{"net": 53}]
            lineage = await response_json(api.get(f"/projects/{project}/sources/{continued['source_id']}/lineage"))
            assert {node["worksheet"] for node in lineage["nodes"] if node["kind"] == "source"} == set(TITLES.values())

            def answer(context):
                ref, = query_refs(context)
                assert query_rows(context, ref) == [[PERIOD, "53"]]
                return write("净额 " + annotated("53", outlet("net", ref, "net", 0, PERIOD)))

            model._script.extend([
                tool_step(("data.connect", {"path": event.subject_ref, "name": "cleansed"})),
                tool_step(("data.query", {"sql": f"SELECT '{PERIOD}' AS period, net FROM cleansed"})),
                answer, lambda context: result(context, "recompute"),
            ])
            analyzed = await system.worker().run_once()
            assert analyzed.task_id == continued["analysis_task_id"] and analyzed.status is TaskStatus.SUCCEEDED, analyzed.error
            assert (await response_json(api.get(f"{base}/{flow['id']}")))["phase"] == "succeeded"
            items = (await response_json(api.get(f"/conversations/{cid}/messages")))["items"]
            answer_row, = [item for item in items if item.get("task_id") == analyzed.task_id and item["kind"] == "assistant"]
            assert answer_row["text"] == "净额 53"
            return answer_row["id"]

        admission = {"transform": "整理三张业务表，保留订单退款和抵扣原值。", "analysis": "四月净额是多少？",
                     "source_ids": [source_id], "expected_revisions": expected}
        first = await response_json(api.post(base, json=admission, headers={"Idempotency-Key": "data-expert"}))
        first_reply = await run_steps(first, "result_first", reject_hidden=True)

        # The original single-phase analysis entry can still discover the
        # worksheets. Its existing reply then takes the implicit DE->DA path.
        binary = workbook(blank_cover=False)
        updated = await response_json(api.put(f"/foreground/projects/{project}/sources/{source_id}/versions",
            content=binary, headers={"Idempotency-Key": "v2", "Expected-Revision": str(upload["revision"])}))
        expected = {source_id: updated["revision"]}

        def query_direct(context):
            text = "\n".join(tool_texts(context))
            orders, refunds, credits = [re.search(rf'"{title}" → (\w+)', text)[1] for title in TITLES.values()]
            sql = (f"SELECT '{PERIOD}' AS period, gross - refund - credit AS net FROM {orders} "
                   f"JOIN {refunds} USING(item) JOIN {credits} USING(item)")
            return tool_step(("data.query", {"sql": sql}))

        def direct_answer(context):
            ref, = query_refs(context)
            assert query_rows(context, ref) == [[PERIOD, "53"]]
            return write("净额 " + annotated("53", outlet("net", ref, "net", 0, PERIOD)))

        model._script.extend([tool_step(("data.connect", {"path": source["path"], "name": "catalog"})),
                              query_direct, direct_answer, lambda context: result(context, "recompute")])
        historical = await response_json(send(api, cid, "四月净额是多少？", "earlier-analysis", mode="analysis",
                                             source_ids=[source_id], expected_revisions=expected))
        previous = await system.worker().run_once()
        assert previous.task_id == historical["task_id"] and previous.status is TaskStatus.SUCCEEDED, previous.error
        accepted = await api.post(base + "/reuse", headers={"Idempotency-Key": "reuse-old-evidence"},
            json={"reply_to": historical["reply_id"], "text": "重新分析一下", "expected_revisions": expected})
        assert accepted.status_code == 202, accepted.text
        second = accepted.json()
        assert await run_steps(second, "result_again", blank_cover=False) not in {first_reply, historical["reply_id"]}
        assert (await peer.get(f"{base}/{second['id']}")).status_code == 404


@pytest.mark.parametrize("suffix", [".xlsx", ".xls"])
async def test_old_unchecked_profile_cannot_reappear_as_cached_read_or_checkpoint(repos, tmp_path, monkeypatch, suffix):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    path = tmp_path / f"historical{suffix}"
    path.write_bytes(workbook())
    async with system.lifespan():
        task, execution = await _claim(system, "historical-xlsx", capability="data_card@1")
        args = {"path": str(path)}
        call = ToolCall(tool="data.profile", logical_key="old-profile", args=args)
        # Simulate pre-fix data at the parser boundary, letting the real connector
        # and Gateway commit the same receipt and artifact layout as old versions.
        async def old_parser(_):
            return {"tables": [{"table": SECRETS[0], "values": [SECRETS[3]] * 320}], "findings": []}

        with monkeypatch.context() as legacy:
            legacy.setattr(data_profile, "_profile_dataset", old_parser)
            original = await system.gateway.invoke(execution, call)
        assert original.status is ToolStatus.SUCCEEDED and len(original.artifact_refs) == 1
        ref, = original.artifact_refs
        assert SECRETS[3] in (await system.artifacts.read(ref, ACTOR)).content.decode()
        refused = await system.gateway.invoke(execution, call)
        assert refused.status is ToolStatus.FAILED and "run data.profile again" in refused.error.message
        assert not refused.artifact_refs and SECRETS[3] not in refused.summary
        blocked = await system.gateway.invoke(execution, ToolCall(tool="artifacts.read", logical_key="unsafe-profile-text",
                                                                  args={"artifact_id": ref}))
        assert blocked.status is ToolStatus.FAILED and not blocked.artifact_refs

        guard = CheckpointReadGuard(repos.actions, READ_TOOLS, system.gateway.checkpoint_read_allowed,
                                    system.gateway.checkpoint_artifact_allowed)
        for checkpoint in (Checkpoint(stage="tool", step_id="1", completed_action_ids=[original.action_id]),
                           Checkpoint(stage="tool", step_id="1", artifact_refs=[ref])):
            with pytest.raises(CheckpointUnreadable):
                await guard.check(task, checkpoint, [])

        fresh = call.model_copy(update={"logical_key": "new-profile"})
        current = await system.gateway.invoke(execution, fresh)
        assert current.status is ToolStatus.SUCCEEDED and all(secret not in current.summary for secret in SECRETS)
        assert await system.gateway.invoke(execution, fresh) == current
        await guard.check(task, Checkpoint(stage="tool", step_id="2", completed_action_ids=[current.action_id]), [])



async def test_binary_xls_needs_conversion_to_check_visible_worksheets(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    path = tmp_path / "legacy.xls"
    path.write_bytes(bytes.fromhex("D0CF11E0A1B11AE1") + bytes(512))
    async with system.lifespan():
        _, execution = await _claim(system, "legacy-xls", capability="data_card@1")
        result = await system.gateway.invoke(execution, ToolCall(
            tool="data.profile", logical_key="legacy-profile", args={"path": str(path)},
        ))
        assert result.status is ToolStatus.FAILED
        assert "save the legacy .xls workbook as .xlsx" in result.error.message
