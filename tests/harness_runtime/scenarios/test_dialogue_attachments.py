"""Private uploads go through the same worker, authority checks and SQL tools as project data."""
import asyncio
from base64 import b64decode
import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import httpx
import openai
import pytest
from openpyxl import Workbook
from PIL import Image

from harness.runtime.models import ModelConfig, ScriptedModelAdapter, tool_step
from harness.runtime.models.openai_responses import OpenAIResponsesAdapter
from harness.contracts import TaskStatus
from harness.tools.connectors.data import ReadonlySource, open_readonly, register_source
from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients, response_json, send, setup
from .test_data_analysis_end_to_end import query_refs
from .test_w5_da1_analysis import annotated, outlet, published_archive
from .test_w6_s4b_memory import result, write
from .test_w7_data_transform import pipeline, submit
from .test_worker import ACCEPTANCE


def pilot_paths(root):
    scope_dir = sha256(ACTOR.scope_id.encode()).hexdigest()[:24]
    return [str(root / "data" / ACTOR.scope_id), str(root / "versions" / scope_dir)]


def workbook_bytes(seats=(21, 32)):
    buffer = BytesIO()
    book = Workbook()
    sheet = book.active
    sheet.append(["seats"])
    for value in seats:
        sheet.append([value])
    book.save(buffer)
    return buffer.getvalue()


def test_workbook_readonly_query(tmp_path):
    path = tmp_path / "capacity.xlsx"
    path.write_bytes(workbook_bytes())
    meta = register_source(path, "xlsx", "capacity", [], None)
    assert meta["row_count"] == 2
    with open_readonly([ReadonlySource(path, "xlsx", meta["primary"], meta["tables"])]) as con:
        assert con.execute("select sum(seats) from capacity").fetchone() == (53,)


@pytest.mark.asyncio
async def test_private_table_upload_worker_and_project_version(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter(), paths=pilot_paths(tmp_path))
    binary = workbook_bytes()
    async with system.lifespan(), clients(system) as (api, same, other):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        where = f"/conversations/{cid}/attachments"
        kw = {"params": {"filename": "seats.xlsx"}, "headers": {"Idempotency-Key": "upload"}, "content": binary}
        # Exactly one payload wins a concurrent idempotent upload, including a
        # rival filename with a different suffix (two possible version paths).
        race = dict(kw, headers={"Idempotency-Key":"race"})
        rival = dict(race, params={"filename": "other.csv"}, content=b"a,b\\n1,2\\n")
        results = await asyncio.gather(api.post(where, **race), api.post(where, **rival))
        assert sorted(r.status_code for r in results) == [201, 409]
        winner = next(r.json() for r in results if r.status_code == 201)
        versions = await system.repos.subscriptions.current_versions((await system.dialogue.store.lookup(
            "attachments",winner["id"]))["scope_id"], None)
        assert len([path for path in versions if winner["id"] in path]) == 1
        first = await response_json(api.post(where, **kw))
        assert first == await response_json(api.post(where, **kw))
        assert (await api.post(where, **(kw | {"content": b"changed"}))).status_code == 409
        for other_api in (same, other):
            assert (await other_api.get(where + "/" + first["id"])).status_code == 404
        ordinary = (await response_json(api.post("/conversations", json={})))["id"]
        assert (await send(api, ordinary, "read", "other", mode="analysis", attachment_ids=[first["id"]])).status_code == 404
        info = await system.dialogue.store.lookup("attachments", first["id"])
        path = Path(info["logical"])
        assert Path(info["physical"]).is_relative_to(Path(pilot_paths(tmp_path)[1]))
        peer_project = (await response_json(same.post("/projects", json={"name":"peer"})))["id"]
        assert (await same.post(f"/projects/{peer_project}/sources",
                                json={"path":str(path.parents[2])})).status_code == 404
        for candidate in (info["logical"],info["physical"]):
            refused = await same.post("/tasks", headers={"Idempotency-Key":"private-raw"},
                                      json={"goal":"sum","capability_ref":"data_analysis@5",
                                            "input_refs":["file:"+candidate]})
            assert refused.status_code == 400, refused.text
            assert (await same.put("/datasets/versions",params={"source_path":candidate},
                                   headers={"Idempotency-Key":"bypass"},content=b"x")).status_code in (400,403)
            assert (await same.post(f"/projects/{peer_project}/sources",
                                    json={"path":candidate})).status_code == 404
        assert first["id"] not in (await same.get(f"/projects/{peer_project}/available-sources")).text
        def analysis(ctx):
            ref = query_refs(ctx)[-1]
            answer = annotated("53", outlet("seats", ref, "seats", 0, "2030-04"))
            return write("2030-04 可用座位数为 " + answer)
        system.runner._model._script.extend([
            tool_step(("data.connect", {"path": str(path), "name": "seats"})),
            tool_step(("data.query", {"sql": "SELECT '2030-04' AS period, SUM(seats)::BIGINT AS seats FROM seats"})),
            analysis, lambda ctx: result(ctx, "recompute")])
        message = await response_json(send(api, cid, "按当前数据统计座位总数", "da", mode="analysis", attachment_ids=[first["id"]]))
        da = await system.worker().run_once()
        assert da.status is TaskStatus.SUCCEEDED, da.error
        baseline, archive = await published_archive(api, message["task_id"])
        watch_path = archive["sources"][0]["path"]
        watch = await response_json(api.post("/subscriptions", json={
            "goal":"Check seats","subject_ref":watch_path,"resources":[watch_path],"capability_ref":"analysis_watch@1",
            "event_filter":{"kind":"source_changed"}, "baseline_ref":baseline,
            "watch":{"query_index":0,"column":"seats","min_relative_change":0.1}}))
        assert watch["id"] in (await api.get("/subscriptions")).text
        assert watch["id"] not in (await same.get("/subscriptions")).text
        system.runner._model._script.extend([tool_step(("de.run_pipeline", pipeline(path))), submit])
        await response_json(send(api, cid, "清洗座位表", "de", mode="transform", attachment_ids=[first["id"]]))
        run = await system.worker().run_once()
        assert run.status is TaskStatus.SUCCEEDED, run.error
        logical = str(path.parent / "derived_capacity.parquet")
        published = await system.repos.subscriptions.current_versions(ACTOR.scope_id, [logical])
        parquet = Path(published[logical].payload["version_path"])
        assert parquet.is_file() and parquet.is_relative_to(path.parent / "derived")
        for ref in (logical, str(parquet)):
            denied = await same.post("/tasks", headers={"Idempotency-Key":"derived-private"},
                                     json={"goal":"sum","capability_ref":"data_analysis@5","input_refs":["file:"+ref]})
            assert denied.status_code == 400, denied.text
        pid = (await response_json(api.post("/projects", json={"name":"门店"})))["id"]
        project = await response_json(api.post(f"/projects/{pid}/uploads", **kw))
        assert (await same.post(f"/projects/{pid}/uploads", **kw)).status_code == 404
        newer = workbook_bytes((61, 34))
        new = await response_json(api.put(f"/projects/{pid}/sources/{project['source_id']}/versions",
                                  content=newer, headers={"Idempotency-Key":"v2"}))
        assert new["revision"] > project["revision"]
        assert await response_json(api.post(f"/projects/{pid}/uploads", **kw)) == project
        project_cid = (await response_json(api.post("/conversations", json={"project_id":pid})))["id"]
        item = f"/conversations/{project_cid}/attachments/{project['id']}"
        refreshed = await response_json(api.get(item))
        assert refreshed["digest"] == sha256(newer).hexdigest() and refreshed["revision"] == new["revision"]
        assert (await response_json(api.get(item + "/lineage")))["version_event"] == new["event_id"]
        preview = await response_json(api.post(item + "/preview"))
        assert preview["version_event"] == new["event_id"]
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        followup = await response_json(send(api, project_cid, "清洗更新的表", "dupe", mode="transform",
                                       source_ids=[project["source_id"]], attachment_ids=[project["id"]]))
        entry = await system.dialogue.store.run_entry(followup["task_id"])
        assert [p["event"] for p in entry["body"]["selected"]] == [new["event_id"]]


@pytest.mark.asyncio
async def test_generic_routes_keep_private_files_bound_to_their_dialogue(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter(), paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (owner, peer, _):
        conv = await response_json(owner.post("/conversations", json={}))
        doc = await response_json(owner.post(f"/conversations/{conv['id']}/attachments",
                                  params={"filename":"seats.csv"}, headers={"Idempotency-Key":"u"}, content=b"n\n1\n"))
        row = await system.dialogue.store.lookup("attachments", doc["id"])
        full = row["physical"]
        shared = Path(pilot_paths(tmp_path)[1]) / "private-uploads"
        create = {"goal":"draft", "capability_ref":"document_draft@1","acceptance":ACCEPTANCE.model_dump(mode="json")}
        peer_task = await response_json(peer.post("/tasks", headers={"Idempotency-Key":"own"}, json=create))
        for path in [str(shared), str(shared.parent.parent / "private-uploads"), row["logical"], full, "file:"+full]:
            assert (await peer.post("/tasks", headers={"Idempotency-Key":"raw"}, json=create | {"input_refs":[path]})).status_code == 400
            assert (await peer.post("/tasks", headers={"Idempotency-Key":"subject"}, json=create | {"subject_ref":path})).status_code == 400
            assert (await peer.post(f"/tasks/{peer_task['task_id']}/resume", json={"expected_version":1,"input_refs":[path]})).status_code == 400
        for key, cap in [("normal", "table_preview@1"), ("project-preview:reserved", "data_analysis@5")]:
            assert (await peer.post("/tasks", headers={"Idempotency-Key":key},json=create | {"capability_ref":cap})).status_code == 400
        sub = {"goal":"track","subject_ref":full,"resources":[full]}
        assert (await peer.post("/subscriptions", json=sub)).status_code == 404
        assert (await peer.post("/subscriptions", json=sub | {"baseline_ref":"memory:test@1","capability_ref":"analysis_watch@1"})).status_code == 404
        assert (await peer.get("/subscriptions")).json() == []
        evt = {"source":"demo","source_event_id":"public","subject_ref":"example",
               "data":{"kind":"source_changed","path":full,"sha256":"a"*64,"size_bytes":4}}
        assert (await peer.post("/events", json=evt)).status_code == 400
        assert (await peer.post("/events", json=evt | {"subject_ref":row["logical"]})).status_code == 400
        fact = {"kind":"fact","text":"private","summary":"private","source_refs":["file:"+full]}
        assert (await peer.post("/memories", json=fact)).status_code == 400
        assert not (await response_json(peer.get("/memories")))["items"]


@pytest.mark.asyncio
async def test_screenshot_requires_vision_and_passes_real_pixels(repos, tmp_path, monkeypatch):
    seen = []
    def provider(request):
        wire = json.loads(request.content)
        assert request.url.path == "/v1/responses"
        images = [part for m in wire["input"] if isinstance(m.get("content"), list)
                  for part in m["content"] if part["type"] == "input_image"]
        [image] = images
        prefix, encoded = image["image_url"].split(",", 1)
        assert prefix == "data:image/png;base64"
        with Image.open(BytesIO(b64decode(encoded))) as picture:
            seen.append(picture.getpixel((11, 23)))
        return httpx.Response(200,json={"id":"resp_fixture","object":"response","created_at":1,
            "status":"completed","model":"fixture","output":[{"id":"msg_fixture","role":"assistant",
            "type":"message","status":"completed","content":[{"type":"output_text","text":"Image received","annotations":[]}]}],
            "usage":{"input_tokens":64,"output_tokens":3,"total_tokens":67}})
    transport = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    sdk = openai.AsyncOpenAI(base_url="https://fixture.invalid/v1", api_key="test", max_retries=0,http_client=transport)
    model = OpenAIResponsesAdapter(ModelConfig(provider="custom",model="fixture",protocol="openai_responses",
                                               base_url="https://fixture.invalid/v1"), client=sdk)
    monkeypatch.setenv("DARAOS_HARNESS_VISION_ENABLED", "1")
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    buffer = BytesIO()
    Image.new("RGB", (96, 64), (16, 84, 225)).save(buffer, format="PNG")
    raw = buffer.getvalue()
    async with system.lifespan(), clients(system) as (api, same, other):
        cid = (await response_json(api.post("/conversations", json={})))["id"]
        owned = await response_json(api.post(f"/conversations/{cid}/attachments", params={"filename":"orders.png"},
                                   headers={"Idempotency-Key":"pic"}, content=raw))
        aid = owned["id"]
        assert (await same.get(f"/conversations/{cid}/attachments/{aid}")).status_code == 404
        q = "Describe the screenshot"
        assert (await send(api, cid, q, "blocked", skills=[], attachment_ids=[aid])).status_code == 400
        for mode in ("analysis", "transform"):
            rejected = await send(api, cid, q, mode, mode=mode, attachment_ids=[aid])
            assert rejected.status_code == 400 and "image reading" in rejected.text
        system.dialogue.vision_enabled = False
        skills = await response_json(api.get("/dialogue/skills"))
        assert not next(i["enabled"] for i in skills["items"] if i["id"] == "image_read")
        assert (await send(api, cid, q, "disabled", attachment_ids=[aid])).status_code == 400
        system.dialogue.vision_enabled = True
        await response_json(send(api, cid, q, "vision", skills=["image_read"], attachment_ids=[aid]))
        outcome = await system.worker().run_once()
        assert outcome.status is TaskStatus.SUCCEEDED, outcome.error
        assert seen == [(16, 84, 225)]
    await sdk.close()


@pytest.mark.asyncio
async def test_rename_project_keeps_identity_and_owner(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter(), paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, same, other):
        assert (await response_json(api.get("/dialogue/skills")))["project_rename"] == 1
        project = await response_json(api.post("/projects", json={"name": "原名"}))
        url = "/projects/" + project["id"]
        for peer in (same, other):
            assert (await peer.patch(url, json={"name": "other"})).status_code == 404
        assert (await api.patch(url, json={"name": "   "})).status_code == 400
        updated = await response_json(api.patch(url, json={"name": "  调研  "}))
        assert updated == project | {"name": "调研"}
        assert await response_json(api.get(url)) == updated
        await api.delete(url)
        assert (await api.patch(url, json={"name": "again"})).status_code == 404
