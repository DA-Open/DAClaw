"""The verified export flow preserves CSV quoting, empty cells and textual IDs."""

import csv
from hashlib import sha256
from io import StringIO

import pytest

from harness.contracts import TaskStatus
from harness.device_export_workspace import export_directory, initialize_export_directory
from harness.device_workspace import root_identity
from harness.results.checkers.analysis_evidence import AnalysisEvidence
from harness.runtime.models import ScriptedModelAdapter, tool_step

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs
from .test_dialogue import clients, send
from .test_h3b1_workspace import _paired_conversation
from .test_p4a_device_export import _approved, _post, _prepare, _system, _target
from .test_w5_da1_analysis import annotated, outlet
from .test_w6_s4b_memory import result, write

pytestmark = pytest.mark.asyncio


async def test_verified_csv_export_keeps_text_ids_unicode_and_embedded_line_breaks(repos, tmp_path):
    def analysis(context):
        ref, = query_refs(context)
        count = annotated("9", outlet("april", ref, "seats", 0, "2030-04"))
        return write(f"2030-04 座位数 {count}。")

    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, Clock(), model=model)
    async with system.lifespan(), clients(system) as (api, _, __):
        project, cid, device, binding = await _paired_conversation(api)
        uploaded = await api.post(f"/foreground/projects/{project}/uploads", params={"filename": "seats.csv"},
                                  content=b"seats\n2\n7\n", headers={"Idempotency-Key": "export-utf8"})
        assert uploaded.status_code == 201
        sources = (await api.get(f"/projects/{project}/sources")).json()["items"]
        model._script.extend([
            tool_step(("data.connect", {"path": sources[0]["path"], "name": "capacity"})),
            tool_step(("data.query", {"sql": """
                SELECT '2030-04' AS period, sum(seats) AS seats, '007' AS code,
                    NULL::VARCHAR AS optional, '一,二' AS separated, '中文"引号' AS quoted,
                    '首行' || chr(10) || '下一行' AS multiline
                FROM capacity
            """})),
            analysis, lambda context: result(context, "recompute"),
        ])
        posted = await send(api, cid, "核算 2030-04 的原始许可座位。", "review", mode="analysis",
                            source_ids=[uploaded.json()["source_id"]])
        assert posted.status_code == 202
        receipt = posted.json()
        verified = await system.worker().run_once()
        assert verified.status is TaskStatus.SUCCEEDED, verified.error
        task = await system.tasks.get(ACTOR.scope_id, verified.task_id)
        reader = AnalysisEvidence(task, system.artifacts, repos.artifacts, await repos.actions.list_for_task(task.id))
        query, = query_refs(model.calls[-1])
        csv_id = (await reader.table(query)).record.csv_ref
        choices = await api.get(f"/conversations/{cid}/messages/{receipt['reply_id']}/device-export-sources")
        assert csv_id in {row["artifact_id"] for row in choices.json()["items"]}

        root = tmp_path / "本机结果"
        root.mkdir()
        identity = root_identity(root)
        initialize_export_directory(root, identity)
        prepared = await _prepare(api, device, _target(cid, receipt, csv_id, binding))
        await _approved(api, device, prepared)
        data = await _post(api, device, "content", prepared)
        assert data.status_code == 200
        verified_sha = prepared["sha256"]
        assert sha256(data.content).hexdigest() == verified_sha
        permission = (await _post(api, device, "begin-write", prepared)).json()
        output = root / "DaraExports" / "月度核算.csv"
        name = output.name
        with export_directory(root, identity) as folder:
            temporary, identity_of_stage = folder.stage(data.content)
            folder.publish(temporary, name, identity_of_stage)
            assert folder.proof(name, identity_of_stage, verified_sha, len(data.content))
            with pytest.raises(FileExistsError):
                folder.publish(temporary, name, identity_of_stage)
            folder.discard(temporary, identity_of_stage)
        result_receipt = await _post(api, device, "receipt", prepared, permit=permission["permit"],
                                     outcome="written", sha256=verified_sha)
        assert result_receipt.json()["status"] == "written"
        assert output.read_bytes() == data.content
        assert list(csv.DictReader(StringIO(output.read_text(encoding="utf-8")))) == [{
            "period": "2030-04", "seats": "9", "code": "007", "optional": "",
            "separated": "一,二", "quoted": '中文"引号', "multiline": "首行\n下一行",
        }]
