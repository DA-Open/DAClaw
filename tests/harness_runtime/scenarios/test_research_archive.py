"""Authenticated research archival uses real synthesis and immutable export bytes."""
import io
import json
from hashlib import sha256

from openpyxl import load_workbook
import pytest

from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.contracts import TaskStatus
from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio

BASE = "/research/runs"


def export_path(run_id, format="jsonl"):
    return f"{BASE}/{run_id}/files/{format}"


async def test_real_sql_archive_bytes_stable_after_service_reopen_and_not_shared(repos, tmp_path, monkeypatch):
    from agent.data_agent import synth

    generator = synth.synth_s3eval
    generations = []

    def observe(**values):
        generations.append(values)
        return generator(**values)

    monkeypatch.setattr(synth, "synth_s3eval", observe)
    app = setup(tmp_path, repos, ScriptedModelAdapter())
    headers = {"Idempotency-Key": "archive-sql-fixture"}
    body = {"producer": "sql_exec", "mode": "training", "style": "s3eval", "difficulty": "easy",
            "count": 2, "formats": ["jsonl", "xlsx"]}
    async with app.lifespan(), clients(app) as (api, peer, foreign):
        assert (await api.get(BASE, headers={"Authorization": ""})).status_code == 401
        denied = await peer.post(BASE, headers=headers, json=body | {"rows": [{"kind": "forged"}]})
        assert denied.status_code == 400
        response = await api.post(BASE, headers=headers, json=body)
        assert response.status_code == 200, response.text
        run = response.json()
        assert run["status"] == "ready" and run["n_rows"] == 2 and run["producer"] == "sql_exec"
        assert run["columns"] == ["table", "sql", "answer", "difficulty"]
        for example in run["preview"]:
            threshold = int(example["sql"].split(">")[-1])
            assert list(example["answer"][0].values()) == [sum(row["amount"] > threshold for row in example["table"]["rows"])]
        exports = {}
        for file in run["files"]:
            original = await api.get(export_path(run["id"], file["format"]))
            assert original.status_code == 200
            assert sha256(original.content).hexdigest() == file["sha256"]
            assert original.headers["X-Content-Hash"] == "sha256:" + file["sha256"]
            exports[file["format"]] = original.content
        assert [json.loads(line) for line in exports["jsonl"].splitlines()] == run["preview"]
        book = load_workbook(io.BytesIO(exports["xlsx"]))
        assert book.active["B2"].value == run["preview"][0]["sql"]
        for stranger in (peer, foreign):
            assert (await stranger.get(BASE)).json()["items"] == []
            assert (await stranger.get(f"{BASE}/{run['id']}")).status_code == 404
            assert (await stranger.get(export_path(run["id"]))).status_code == 404
            assert (await stranger.delete(f"{BASE}/{run['id']}")).status_code == 404

    reopened = setup(tmp_path, repos, ScriptedModelAdapter())
    async with reopened.lifespan(), clients(reopened) as (other_browser, _, __):
        listed = (await other_browser.get(BASE)).json()["items"]
        assert [value["id"] for value in listed] == [run["id"]]
        assert "preview" not in listed[0]
        for format, data in exports.items():
            assert (await other_browser.get(export_path(run["id"], format))).content == data
        assert (await other_browser.get(export_path(run["id"], "csv"))).status_code == 404
        assert (await other_browser.post(BASE, headers=headers, json=body)).json()["id"] == run["id"]
        assert len(generations) == 1
        assert (await other_browser.delete(f"{BASE}/{run['id']}")).status_code == 200
        assert (await other_browser.get(export_path(run["id"]))).status_code == 404
        assert (await other_browser.post(BASE, headers=headers, json=body)).status_code == 409


async def test_model_archive_uses_native_worker_then_denies_copy_after_source_is_deleted(repos, tmp_path):
    model = ScriptedModelAdapter([result_step('[{"sample": "auto archive fixture", "score": 23}]')])
    app = setup(tmp_path, repos, model)
    prompt = ("生成虚构的科研表格。用户的列与数据要求：一行样表\n\n"
              "输出 1 行。请仅返回由 JSON 对象组成的 JSON 数组，不要写说明。")
    async with app.lifespan():
        async with clients(app) as (api, peer, _):
            conversation = (await api.post("/conversations", json={"title": "科研数据合成"})).json()["id"]
            args = {"producer": "dialogue", "mode": "table", "count": 1, "formats": ["jsonl", "csv"],
                    "conversation_id": conversation, "prompt": prompt}
            headers = {"Idempotency-Key": "model-archive-fixture"}
            assert (await peer.post(BASE, headers=headers, json=args)).status_code == 404
            response = await api.post(BASE, headers=headers, json=args)
            assert response.status_code == 200, response.text
            reserved = response.json()
            assert reserved["status"] == "pending"
            target = reserved["origin"]["message_id"]
            assert target.endswith(":assistant")
            run_id = reserved["id"]

        # The submitting browser is closed. The regular worker and archive scheduler finish the accepted job.
        outcome = await app.worker().run_once()
        assert outcome and outcome.status is TaskStatus.SUCCEEDED
        await app.research_archive.tick()
        async with clients(app) as (api, peer, _):
            detail = (await api.get(f"{BASE}/{run_id}")).json()
            assert detail["status"] == "ready", detail
            assert detail["preview"] == [{"sample": "auto archive fixture", "score": 23}]
            assert detail["origin"] == {"conversation_id": conversation, "message_id": target}
            assert (await api.get(export_path(run_id))).json() == detail["preview"][0]
            assert len(model.calls) == 1
            assert (await peer.get(export_path(run_id))).status_code == 404
            assert (await api.delete(f"/conversations/{conversation}")).status_code == 200
            assert (await api.get(export_path(run_id))).status_code == 404
            assert (await api.get(f"{BASE}/{run_id}")).status_code == 404
            tombstone = (await api.get(BASE)).json()["items"][0]
            assert tombstone["status"] == "unavailable" and tombstone["origin"] is None and tombstone["n_rows"] is None
            assert (await api.delete(f"{BASE}/{run_id}")).status_code == 200
