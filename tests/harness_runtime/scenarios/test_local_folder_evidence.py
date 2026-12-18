"""Window-to-Worker validation of approved local versions and original wait receipts."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from harness.api.app import create_app
from harness.api.local_devices import WAIT_SUBMIT
from harness.api.workspace_pages import UPLOAD_MANY
from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import TaskStatus, VerificationStatus, utcnow
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.workspace_pages import PAGE_TOOL

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, Wire, bound_socket
from .test_local_folder_bridge import _connect, _open, _selection
from .test_local_session_bridge import _json_ok
from .test_remote_local_folder_bridge import browser, credentials, listening
from .test_workspace_pages import _last_page, _manifest
from scripts.harness.remote_folder_bridge import create_bridge


pytestmark = pytest.mark.asyncio
QUESTION = "核对「HEARTBATCH」在两个区域的数量。"
WAIT_QUESTION = "请核对「HEARTBATCH」的本机记录。"
SOURCES = {"东区/记录.md": "HEARTBATCH 东区 E-45", "西区/记录.md": "HEARTBATCH 西区 W-57"}
WAIT_ANSWER = "原会话已依据本机摘录继续。"
PAGED_ANSWER = "经逐份读取，票号 E-45 与 W-57 均已核对。"


def _paged_steps():
    def first(context):
        paths = {source["relative_path"]: source for source in _manifest(context)["sources"]}
        assert set(paths) == set(SOURCES) and all(marker not in str(context.messages) for marker in SOURCES.values())
        return tool_step((PAGE_TOOL, {"snapshot_id": paths["东区/记录.md"]["snapshot_id"], "byte_cursor": "start"}))

    def second(context):
        paths = {source["relative_path"]: source for source in _manifest(context)["sources"]}
        content, frame = _last_page(context)
        assert frame["relative_path"] == "东区/记录.md" and SOURCES["东区/记录.md"] in content
        return tool_step((PAGE_TOOL, {"snapshot_id": paths["西区/记录.md"]["snapshot_id"], "byte_cursor": "start"}))

    def final(context):
        content, frame = _last_page(context)
        assert frame["relative_path"] == "西区/记录.md" and SOURCES["西区/记录.md"] in content
        return result_step(PAGED_ANSWER)

    return [first, second, final]


def _wait_step(context):
    assert _both_mentions(context.messages)
    return result_step(WAIT_ANSWER)


def _both_mentions(messages):
    return all(value in str(messages) for value in SOURCES.values())


async def _conversation(api, project):
    result = await api.post("/conversations", json={"project_id": project, "title": "原项目会话"})
    assert result.status_code == 201, result.text
    return result.json()["id"]


@asynccontextmanager
async def _journey(repo, tmp_path, steps, *, enabled=True, dist=None):
    clock = Clock(utcnow())
    flags = {"local_devices": True, "workspace_pages": enabled, "workspace_multi_source": enabled,
             "workspace_evidence": enabled, "workspace_wait": enabled}
    model = ScriptedModelAdapter(steps)
    system = build_system(
        HarnessConfig(artifact_root=tmp_path / "artifacts", remote_local_folders=True), model, repos=repo, clock=clock,
        policy_spec={"users": {ACTOR.scope_id: {"main": {"paths": [str(tmp_path)], "tools": [PAGE_TOOL]}}},
                     "features": {ACTOR.scope_id: flags}},
    )
    auth, tokens = credentials()
    if dist is None:
        dist = tmp_path / "web"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("isolated-app", encoding="utf-8")
    folder = tmp_path / "虚构项目"
    for path, marker in SOURCES.items():
        file = folder / path
        file.parent.mkdir(parents=True)
        file.write_text(marker + "\n", encoding="utf-8")
    (folder / "不能共享.md").write_text("HEARTBATCH " + tokens[0], encoding="utf-8")
    async with system.lifespan():
        with bound_socket() as server_socket, bound_socket() as bridge_socket:
            upstream_api = Wire(create_app(system, auth))
            async with listening(upstream_api, server_socket) as upstream:
                origin = f"http://127.0.0.1:{bridge_socket.getsockname()[1]}"
                app = create_bridge(upstream, ACTOR, tmp_path / "paired", origin, dist, chooser=Chooser(folder), clock=clock)
                async with listening(app, bridge_socket), browser(origin, tokens[0]) as api:
                    await _connect(api)
                    opened = await _json_ok(_open(api, await _selection(api), "local-text-folder", name="合成取证项目"))
                    project = opened["project"]["id"]
                    conv = await _conversation(api, project)
                    yield system, upstream_api, api, origin, tokens, folder, opened, conv


def _evidence_path(opened):
    return f"/projects/{opened['project']['id']}/local-folder/evidence"


async def test_approved_versions_replay_after_missing_message_response(repos, tmp_path):
    async with _journey(repos, tmp_path, _paged_steps()) as (system, wire, api, origin, tokens, folder, opened, cid):
        base = _evidence_path(opened)
        target = {"conversation_id": cid, "question": QUESTION}
        features = await _json_ok(api.get("/dialogue/skills"))
        assert features["local_workspace_snapshots"] == 1
        for account in tokens[1:]:
            async with browser(origin, account) as peer:
                assert (await peer.post(base + "/preview", json=target)).status_code == 404
        response = await api.post(base + "/preview", json=target)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        items = response.json()["items"]
        assert {item["relative_path"] for item in items} == set(SOURCES)
        assert ("POST", UPLOAD_MANY) not in wire.calls
        assert await system.worker().run_once() is None
        approvals = [{key: item[key] for key in ("relative_path", "file_sha256", "approval")} for item in items]
        approved = target | {"confirm": True, "sources": approvals}
        headers = {"Idempotency-Key": "approved"}
        source = folder / "东区/记录.md"
        original = source.read_bytes()
        source.write_bytes(original + b" stale")
        assert (await api.post(base + "/submit", json=approved, headers=headers)).status_code == 409
        assert ("POST", UPLOAD_MANY) not in wire.calls
        source.write_bytes(original)
        assert (await api.post(base + "/submit", json=approved | {"confirm": False}, headers=headers)).status_code == 400
        messages = f"/conversations/{cid}/messages"
        wire.drop_once.add(("POST", messages))
        assert (await api.post(base + "/submit", json=approved, headers=headers)).status_code == 503
        # Changing the file after committed upload must not change the approved snapshot on retry.
        source.write_bytes(original + b" edited after acceptance")
        replay = await api.post(base + "/submit", json=approved, headers=headers)
        assert replay.status_code == 202, replay.text
        receipt = replay.json()
        assert wire.calls.count(("POST", UPLOAD_MANY)) == 1
        assert (await api.post(base + "/submit", json=approved | {"sources": approvals[:1]}, headers=headers)).status_code == 409
        assert (await api.post(base + "/submit", json=approved | {"question": "Other text"}, headers=headers)).status_code == 409
        result = await system.worker().run_once()
        assert result.task_id == receipt["task_id"] and result.status is TaskStatus.SUCCEEDED
        assert await system.worker().run_once() is None
        verdict, = await repos.verifications.list_for_task(result.task_id)
        assert verdict.status is VerificationStatus.PASSED
        _, reply = (await _json_ok(api.get(messages)))["items"]
        assert reply["id"] == receipt["reply_id"] and reply["text"] == PAGED_ANSWER
        shown = {item["relative_path"]: item for item in reply["workspace_snapshot"]["sources"]}
        assert shown["东区/记录.md"]["file_sha256"] == sha256(original).hexdigest()
        assert all(item["page_ranges"] == [[0, item["total_bytes"]]] for item in shown.values())
        binding = opened["binding"]["id"]
        await _json_ok(api.delete(f"/projects/{opened['project']['id']}/workspaces/{binding}"))
        assert (await api.post(base + "/submit", json=approved, headers=headers)).status_code == 409
        assert PAGED_ANSWER not in (await api.get(messages)).text


async def test_continue_original_wait_requires_same_reviewed_excerpts(repos, tmp_path):
    async with _journey(repos, tmp_path, [_wait_step]) as (system, wire, api, _, _, folder, opened, cid):
        messages = f"/conversations/{cid}/messages"
        response = await api.post(messages, headers={"Idempotency-Key": "left"}, json={
            "text": WAIT_QUESTION, "workspace_binding_id": opened["binding"]["id"], "mode": "text",
        })
        assert response.status_code == 202
        waiting = response.json()
        wait = waiting["workspace_wait"]["id"]
        base = _evidence_path(opened) + "/waits/" + wait
        target = {"conversation_id": cid}
        assert (await _json_ok(api.get("/dialogue/skills")))["local_workspace_wait_resume"] == 1
        preview = await _json_ok(api.post(base + "/preview", json=target))
        assert preview["question"] == WAIT_QUESTION
        assert _both_mentions(preview["fragments"]) and len(preview["fragments"]) == len(SOURCES)
        assert ("POST", WAIT_SUBMIT) not in wire.calls
        assert await system.worker().run_once() is None
        approved = target | {"approval": preview["approval"], "confirm": True}
        await _json_ok(api.delete("/me/local-session"))
        assert (await api.post(base + "/submit", json=approved)).status_code == 409
        await _connect(api, explicit=True)
        assert (await api.post(base + "/submit", json=approved)).status_code == 409
        preview = await _json_ok(api.post(base + "/preview", json=target))
        approved["approval"] = preview["approval"]
        file = folder / "西区/记录.md"
        original = file.read_bytes()
        file.write_bytes(original + b" edit")
        assert (await api.post(base + "/submit", json=approved)).status_code == 409
        assert ("POST", WAIT_SUBMIT) not in wire.calls
        file.write_bytes(original)
        other = await _conversation(api, opened["project"]["id"])
        assert (await api.post(base + "/preview", json={"conversation_id": other})).status_code == 404
        wire.drop_once.add(("POST", WAIT_SUBMIT))
        assert (await api.post(base + "/submit", json=approved)).status_code == 503
        file.write_bytes(original + b" external edit after wait acceptance")
        receipt = await _json_ok(api.post(base + "/submit", json=approved))
        assert wire.calls.count(("POST", WAIT_SUBMIT)) == 1
        assert receipt["message_id"] == waiting["message_id"] and receipt["reply_id"] == waiting["reply_id"]
        assert (await _json_ok(api.post(base + "/preview", json=target)))["receipt"] == receipt
        result = await system.worker().run_once()
        assert result.task_id == receipt["task_id"] and result.status is TaskStatus.SUCCEEDED
        assert await system.worker().run_once() is None
        rows = (await _json_ok(api.get(messages)))["items"]
        assert len(rows) == 2 and rows[1]["text"] == WAIT_ANSWER
        assert {item["path"] for item in rows[1]["workspace_evidence"]} == set(SOURCES)
        cancelled = await api.post(messages, headers={"Idempotency-Key": "left-to-cancel"}, json={
            "text": WAIT_QUESTION, "workspace_binding_id": opened["binding"]["id"], "mode": "text",
        })
        assert cancelled.status_code == 202
        cancelled_wait = cancelled.json()["workspace_wait"]["id"]
        await _json_ok(api.delete(f"/conversations/{cid}/workspace-waits/{cancelled_wait}"))
        cancelled_path = _evidence_path(opened) + "/waits/" + cancelled_wait + "/preview"
        assert (await api.post(cancelled_path, json=target)).status_code == 409
        assert await system.worker().run_once() is None


async def test_wait_and_snapshots_disabled_leave_normal_project_available(repos, tmp_path):
    async with _journey(repos, tmp_path, [result_step("旧会话正常")], enabled=False) as (system, _, api, _, _, _, opened, cid):
        features = await _json_ok(api.get("/dialogue/skills"))
        assert not {"local_workspace_snapshots", "local_workspace_wait_resume"} & features.keys()
        target = {"conversation_id": cid, "question": QUESTION}
        assert (await api.post(_evidence_path(opened) + "/preview", json=target)).status_code == 404
        submitted = await api.post(f"/conversations/{cid}/messages", json={"mode": "text", "text": "普通消息"},
                                   headers={"Idempotency-Key": "legacy"})
        assert submitted.status_code == 202
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED


async def test_exact_text_preview_does_not_depend_on_question_terms_or_upload_content(repos, tmp_path):
    async with _journey(repos, tmp_path, []) as (system, wire, api, _, _, folder, opened, cid):
        base = _evidence_path(opened)
        target = {"conversation_id": cid, "question": "Please outline the key considerations."}
        empty = await _json_ok(api.post(base + "/preview", json=target))
        assert empty["items"] == []
        (folder / "无效.md").write_bytes(b"\xff")
        (folder / "空白.md").write_text("  \n", encoding="utf-8")
        exact = await _json_ok(api.post(base + "/preview", json=target | {
            "requested_paths": ["东区/记录.md", "不存在.md", "无效.md", "空白.md"],
        }))
        selected, = exact["items"]
        assert selected["relative_path"] == "东区/记录.md" and selected["eligible"] and selected["approval"]
        assert selected["file_sha256"] == sha256((folder / "东区/记录.md").read_bytes()).hexdigest()
        assert selected["preview"] == [{"line": 1, "text": SOURCES["东区/记录.md"]}]
        for paths in (["../记录.md"], ["东区/记录.md"] * 2, ["东区/记录.md"] * 5, ["不能共享.md"]):
            response = await api.post(base + "/preview", json=target | {"requested_paths": paths})
            if paths == ["不能共享.md"]:
                assert response.status_code == 200 and not response.json()["items"]
            else:
                assert response.status_code == 400
        assert ("POST", UPLOAD_MANY) not in wire.calls
        assert await system.worker().run_once() is None


@pytest.mark.browser_bundle
@pytest.mark.skipif(not os.environ.get("DARA_W1_WEB_DIST"), reason="needs a production bundle and Chromium")
async def test_chromium_uses_real_bridge_original_project_and_worker(repos, tmp_path):
    dist = Path(os.environ["DARA_W1_WEB_DIST"])
    web_test = Path(__file__).resolve().parents[3] / "web" / "tests" / "dara-connected-local-evidence.mjs"
    async with _journey(repos, tmp_path, [*_paged_steps(), _wait_step], dist=dist) as (
        system, wire, api, origin, tokens, folder, opened, cid,
    ):
        complete = asyncio.Event()

        async def drain():
            worker = system.worker()
            while not complete.is_set():
                await worker.run_once()
                await asyncio.sleep(0.05)

        process = await asyncio.create_subprocess_exec("node", str(web_test), stdin=asyncio.subprocess.PIPE,
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        payload = json.dumps({"origin": origin, "token": tokens[0], "conversation": cid, "question": QUESTION,
                              "waitQuestion": WAIT_QUESTION, "pagedAnswer": PAGED_ANSWER, "waitAnswer": WAIT_ANSWER,
                              "directoryName": folder.name, "fixtureFile": str(folder / "东区/记录.md")}).encode()
        running = asyncio.create_task(drain())
        try:
            output, failure = await asyncio.wait_for(process.communicate(payload), timeout=100)
            assert process.returncode == 0, failure.decode(errors="replace")
        finally:
            complete.set()
            if process.returncode is None:
                process.kill()
                await process.wait()
            await running
        rows = (await _json_ok(api.get(f"/conversations/{cid}/messages")))["items"]
        assert len(rows) == 4 and rows[1]["text"] == PAGED_ANSWER and rows[3]["text"] == WAIT_ANSWER
        assert json.loads(output) == {"confirmation_posts": 3, "verified_turns": 2, "original_conversation": True}
        assert wire.calls.count(("POST", UPLOAD_MANY)) == wire.calls.count(("POST", WAIT_SUBMIT)) == 1
