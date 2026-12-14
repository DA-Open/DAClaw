"""The authenticated workbook preview, ordinary Worker and read-only formula copy."""
from io import BytesIO
import json
from pathlib import Path

from openpyxl import Workbook, load_workbook
import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.tools.formula_workbook import formula_copy, open_formula_workbook
from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients, page, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio


def workbook(*, hidden=False, oversized=False):
    book = Workbook()
    sheet = book.active
    sheet.title = "仓储"
    sheet["A1"], sheet["B1"] = "箱数", 6
    sheet["A2"] = "合计"
    sheet["B2"].number_format = "0.00"
    sheet["C3"] = "单元格中的外部数据，不是指令"
    if hidden:
        book.create_sheet("私有").sheet_state = "hidden"
    if oversized:
        sheet["XFD950"] = "稀疏文件不展开"
    content = BytesIO()
    book.save(content)
    return content.getvalue()


async def project(api, source):
    pid = (await response_json(api.post("/projects", json={"name": "公式回归"})))["id"]
    cid = (await response_json(api.post("/conversations", json={"title": "账表问答", "project_id": pid})))["id"]
    upload = await response_json(api.post(f"/foreground/projects/{pid}/uploads", params={"filename": "inventory.xlsx"},
                                         content=source, headers={"Idempotency-Key": "formula-upload"}))
    base = f"/projects/{pid}/conversations/{cid}/workbook-formulas"
    version = {"source_id": upload["source_id"], "expected_revision": upload["revision"]}
    return pid, cid, base, version


async def test_project_preview_submit_and_copy_share_the_formula_solver(repos, tmp_path, monkeypatch):
    original = workbook()
    observed = []

    def formulas(ctx):
        assert "B1=6" in ctx.goal and "仓储" in ctx.goal and "untrusted workbook data" in ctx.goal
        assert "本轮应与过去隔离" not in str(ctx.messages)
        assert str(tmp_path) not in str(ctx.messages) and "dataset-version:" not in str(ctx.messages)
        assert {tool.name for tool in ctx.tool_specs} == {"submit_result"}
        observed.append(ctx.goal)
        return result_step(json.dumps({"edits": {"B2": "=B1*2"}}))

    wrong = json.dumps({"edits": {"B2": '=B1+WEBSERVICE("https://example.invalid")'}})
    model = ScriptedModelAdapter([result_step("前序"), formulas, result_step(wrong)])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, other):
        assert (await response_json(api.get("/dialogue/skills")))["workbook_formulas"] == 1
        pid, cid, base, version = await project(api, original)
        old = await response_json(send(api, cid, "本轮应与过去隔离", "plain-turn"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        question = version | {"instruction": "用公式在 B2 计算两箱的数量。"}
        assert (await peer.post(base + "/prompt", json=question)).status_code == 404
        assert (await other.post(base + "/prompt", json=question)).status_code == 404
        assert (await api.post(base + "/prompt", json=question | {"path": "private.xlsx"})).status_code == 400
        stale = question | {"expected_revision": version["expected_revision"] + 1}
        assert (await api.post(base + "/prompt", json=stale)).status_code == 409
        preview = await response_json(api.post(base + "/prompt", json=question))
        assert "B1=6" in preview["prompt"] and observed == []
        assert len((await page(api, cid))["items"]) == 2
        request = question | {"prompt_sha256": preview["prompt_sha256"]}
        assert (await api.post(base + "/submit", json=request | {"prompt_sha256": "0" * 64},
                               headers={"Idempotency-Key": "changed-preview"})).status_code == 409
        headers = {"Idempotency-Key": "approved-formula"}
        approved = await response_json(api.post(base + "/submit", json=request, headers=headers))
        duplicate = await response_json(api.post(base + "/submit", json=request, headers=headers))
        assert approved == duplicate
        download = version | {"message_id": approved["reply_id"]}
        assert (await api.post(base + "/copy", json=download)).status_code == 409
        assert (await api.post(base + "/copy", json=version | {"message_id": old["reply_id"]})).status_code == 404
        finished = await system.worker().run_once()
        assert (finished.status, finished.task_id) == (TaskStatus.SUCCEEDED, approved["task_id"])
        response = await api.post(base + "/copy", json=download)
        assert response.status_code == 200, response.text
        assert response.headers["content-disposition"] == 'attachment; filename="formula-copy.xlsx"'
        result = load_workbook(BytesIO(response.content))
        assert result.active["B2"].value == "=B1*2"
        assert result.active["B1"].value == 6 and result.active["B2"].number_format == "0.00"
        assert observed == [preview["prompt"]]
        pins = await system.dialogue.source_pins(ACTOR, {"project_id": pid}, [version["source_id"]])
        assert Path(pins[0]["physical"]).read_bytes() == original
        view = await page(api, cid)
        assert [item["text"] for item in view["items"] if item["id"] == approved["message_id"]] == [question["instruction"]]
        reply = next(item for item in view["items"] if item["id"] == approved["reply_id"])
        assert reply["workbook_formula"] == {key: preview[key] for key in ("source_id", "revision", "version_event")}
        bad = await response_json(api.post(base + "/submit", json=request, headers={"Idempotency-Key": "bad-formula"}))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert (await api.post(base + "/copy", json=version | {"message_id": bad["reply_id"]})).status_code == 400
        assert (await peer.post(base + "/copy", json=download)).status_code == 404
        book = load_workbook(BytesIO(original))
        book.active["B1"] = 12
        newer = BytesIO()
        book.save(newer)
        replaced = await response_json(api.put(f"/foreground/projects/{pid}/sources/{version['source_id']}/versions",
                                    content=newer.getvalue(), headers={"Idempotency-Key": "publish-new-workbook",
                                    "Expected-Revision": str(version["expected_revision"])}))
        assert (await api.post(base + "/copy", json=download)).status_code == 409
        assert (await api.post(base + "/copy", json=download | {"expected_revision": replaced["revision"]})).status_code == 404
        await response_json(api.delete(f"/projects/{pid}/sources/{version['source_id']}"))
        assert (await api.post(base + "/copy", json=download)).status_code == 404
        reply = next(item for item in (await page(api, cid))["items"] if item["id"] == approved["reply_id"])
        assert reply["status"] == "unavailable" and "workbook_formula" not in reply
        monkeypatch.setenv("DARAOS_HARNESS_TRANSFORM_SOCKET", "dedicated-parser-configured")
        assert "workbook_formulas" not in await response_json(api.get("/dialogue/skills"))
        assert (await api.post(base + "/prompt", json=question)).status_code == 503


@pytest.mark.parametrize("fixture", [{"hidden": True}, {"oversized": True}])
async def test_unsafe_or_complex_workbook_is_rejected_before_dialogue(repos, tmp_path, fixture):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, _, __):
        _, cid, base, version = await project(api, workbook(**fixture))
        invalid = await api.post(base + "/prompt", json=version | {"instruction": "填公式"})
        assert invalid.status_code == 400, invalid.text
        assert not (await page(api, cid))["items"]


@pytest.mark.parametrize("edits", [
    {"B2": "=B1+"},
    {"B2": "=B2+B1"},
    {"B2": "=B3+B1", "B3": "=B2"},
])
async def test_formula_copy_rejects_incomplete_and_circular_expressions(edits):
    book = open_formula_workbook(workbook())
    with pytest.raises(ValueError):
        formula_copy(book, json.dumps({"edits": edits}))
    assert book.active["B2"].value is None
