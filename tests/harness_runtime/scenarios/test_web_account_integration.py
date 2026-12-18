"""Authenticated settings, actual Model HTTP routing and timeline reactions."""

import asyncio
import json
import os
from base64 import urlsafe_b64encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step
from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients, page, send
from .test_w4_http_ops import response_json

pytestmark = pytest.mark.asyncio


@pytest.fixture
def model_service():
    observed = []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            auth = self.headers["Authorization"]
            observed.append((self.path, auth, None))
            display_names = {"Bearer fixture-key-only-A": "actor-a", "Bearer fixture-key-only-B": "actor-b"}
            if auth not in display_names:
                return self.reply(401, {"error": {"message": auth}})
            return self.reply(200, {"data": [{"id": display_names[auth]}, {"id": auth}]})

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            observed.append((self.path, self.headers["Authorization"], request))
            if request["model"] == "missing":
                return self.reply(404, {"error": {"code": "model_not_found", "message": self.headers["Authorization"]}})
            if request["model"] == "needs-auth":
                return self.reply(401, {"error": {"message": self.headers["Authorization"]}})
            text = "OK" if request["messages"][-1].get("content") == "Reply with OK." else "回答来自个人模型"
            return self.reply(200, {"id": "mock", "object": "chat.completion", "created": 1, "model": request["model"],
                                    "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                                 "finish_reason": "stop"}]})

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/provider/v1", observed
        finally:
            server.shutdown()
            thread.join()


def build(tmp_path, repos, model, endpoint=None):
    policy = {"users": {ACTOR.scope_id: {"main": {"paths": [str(tmp_path)]}}}}
    config = HarnessConfig(artifact_root=tmp_path / "artifacts", data_version_root=tmp_path / "versions",
                           actor_model_key=urlsafe_b64encode(b"test-material-32-bytes-for-vault").decode(),
                           actor_model_test_endpoint=endpoint)
    return build_system(config, model, repos=repos, policy_spec=policy)


async def test_personal_model_config_check_and_worker_route_are_owner_bound(repos, tmp_path, model_service):
    endpoint, observed = model_service
    fixture_key = "fixture-key-only-A"
    system = build(tmp_path, repos, ScriptedModelAdapter([result_step("Shared deployment model reply")]), endpoint)
    async with system.lifespan(), clients(system) as (api, same, other):
        config = {"base_url": endpoint, "model": "actor-a", "api_key": fixture_key}
        save = await response_json(api.put("/me/model", json=config))
        assert save["configured"] and save["api_key_mask"] and fixture_key not in json.dumps(save)
        envelope = (await system.dialogue.store.profile(ACTOR))["model_envelope"]
        assert fixture_key.encode() not in envelope
        assert (await response_json(same.get("/me/model")))["configured"] is False
        assert (await response_json(other.get("/me/model")))["configured"] is False
        assert (await same.post("/me/model/check")).status_code == 400
        assert (await api.put("/me/model", json={**config, "base_url": "https://127.0.0.1"})).status_code == 400
        assert (await response_json(api.post("/me/model/check")))["ok"]
        dara = (await response_json(api.get("/conversations/dara")))["id"]
        ordinary = (await response_json(same.post("/conversations", json={"title": "Actor B"})))["id"]
        await response_json(send(api, dara, "Owner sends a real runtime turn", "a"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        await response_json(send(same, ordinary, "Different account sends a turn", "b"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert (await page(api, dara))["items"][-1]["text"] == "回答来自个人模型"
        assert (await page(same, ordinary))["items"][-1]["text"] == "Shared deployment model reply"
        assert [item[0] for item in observed] == ["/provider/v1/chat/completions"] * 2
        assert {item[1] for item in observed} == {"Bearer " + fixture_key}
        assert "Owner sends a real runtime turn" in str(observed[-1][2])
        assert "Different account" not in str(observed)
        assert (await response_json(api.put("/me/model", json={"base_url": endpoint, "model": "changed"})))["model"] == "changed"
        assert (await response_json(api.delete("/me/model")))["configured"] is False


async def test_model_probes_share_an_actor_quota_before_outbound_calls(repos, tmp_path, model_service, monkeypatch):
    from harness.api import account

    now = 100.0
    monkeypatch.setattr(account, "monotonic", lambda: now)
    endpoint, observed = model_service
    system = build(tmp_path, repos, ScriptedModelAdapter([]), endpoint)
    async with system.lifespan(), clients(system) as (api, peer, _):
        profile = await response_json(api.post("/me/model/profiles", json={
            "name": "Model A", "base_url": endpoint, "model": "actor-a", "api_key": "fixture-key-only-A",
        }))
        profile_id = profile["active_id"]
        listing = {"base_url": endpoint, "profile_id": profile_id}
        assert await response_json(api.post("/me/model/list", json=listing)) == {"items": ["actor-a"]}
        now += 15

        async def probe(index):
            if index % 3 == 0:
                return await api.post("/me/model/list", json=listing)
            if index % 3 == 1:
                return await api.post("/me/model/check")
            return await api.post(f"/me/model/profiles/{profile_id}/check")

        responses = await asyncio.gather(*(probe(index) for index in range(12)))
        assert [item.status_code for item in responses].count(200) == 5
        rejected = [item for item in responses if item.status_code != 200]
        assert len(rejected) == 7
        for result in rejected:
            assert result.status_code == 429 and result.headers["Retry-After"] == "45"
            error = result.json()
            assert error["error_code"] == "limits_exceeded" and error["retryable"]
            assert "45 秒" in error["message"]
        assert len(observed) == 6

        for result in await asyncio.gather(*(probe(index) for index in range(3))):
            assert result.status_code == 429
        assert len(observed) == 6
        assert await response_json(peer.post("/me/model/list", json={
            "base_url": endpoint, "api_key": "fixture-key-only-B",
        })) == {"items": ["actor-b"]}

        now += 44.25
        response = await probe(1)
        assert response.status_code == 429 and response.headers["Retry-After"] == "1"
        now += 0.75
        assert (await probe(2)).json() == {"ok": True}
        response = await probe(0)
        assert response.status_code == 429 and response.headers["Retry-After"] == "15"
        assert len(observed) == 8


async def test_model_list_and_saved_keys_remain_private_after_system_restart(repos, tmp_path, model_service):
    endpoint, observed = model_service
    first_key, second_key = "fixture-key-only-A", "fixture-key-only-B"
    listing = {"base_url": endpoint + "/"}
    system = build(tmp_path, repos, ScriptedModelAdapter([]), endpoint)
    async with system.lifespan(), clients(system) as (first, other_actor, other_scope):
        assert (await first.post("/me/model/list", json=listing)).status_code == 400
        assert await response_json(first.post("/me/model/list", json=listing | {"api_key": first_key})) == {
            "items": ["actor-a"]}
        assert not (await response_json(first.get("/me/model")))["configured"]
        await response_json(first.put("/me/model", json=listing | {"model": "actor-a", "api_key": first_key}))
        await response_json(other_actor.put("/me/model", json=listing | {"model": "actor-b", "api_key": second_key}))
        assert (await other_scope.post("/me/model/list", json=listing)).status_code == 400
    if hasattr(repos, "engine"):
        await repos.engine.dispose()
    restarted = build(tmp_path, repos, ScriptedModelAdapter([]), endpoint)
    async with restarted.lifespan(), clients(restarted) as (first, other_actor, other_scope):
        saved = await response_json(first.get("/me/model"))
        assert saved["model"] == "actor-a" and first_key not in json.dumps(saved)
        assert await response_json(first.post("/me/model/list", json=listing)) == {"items": ["actor-a"]}
        assert await response_json(other_actor.post("/me/model/list", json=listing)) == {"items": ["actor-b"]}
        assert (await first.post("/me/model/list", json={"base_url": "https://other.example/v1"})).status_code == 400
        assert not (await response_json(other_scope.get("/me/model")))["configured"]
        assert [(path, auth) for path, auth, _ in observed] == [
            ("/provider/v1/models", "Bearer " + first_key),
            ("/provider/v1/models", "Bearer " + first_key),
            ("/provider/v1/models", "Bearer " + second_key),
        ]
        await response_json(first.put("/me/model", json=listing | {"model": "missing"}))
        missing = await first.post("/me/model/check")
        assert missing.status_code == 409 and "API 模型 ID" in missing.json()["message"]
        assert first_key not in missing.text
        await response_json(first.put("/me/model", json=listing | {"model": "needs-auth"}))
        unauthenticated = await first.post("/me/model/check")
        assert unauthenticated.status_code == 409 and "HTTP 401" in unauthenticated.json()["message"]
        assert first_key not in unauthenticated.text
        assert (await response_json(other_actor.get("/me/model")))["model"] == "actor-b"


async def test_reaction_and_quote_are_visible_only_in_the_owning_timeline(repos, tmp_path):
    def read_quote(ctx):
        assert '"target":"assistant"' in str(ctx.messages)
        assert "FRESH-QUOTE-TEXT" in str(ctx.messages)
        return result_step("This reply used the quoted answer")

    model = ScriptedModelAdapter([result_step("FRESH-QUOTE-TEXT"), read_quote])
    system = build(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, same, _):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        first = await response_json(send(api, cid, "Show a specific answer", "first"))
        assistant = first["reply_id"]
        reaction = f"/conversations/{cid}/messages/{assistant}/reaction"
        assert (await api.put(reaction, json={"emoji": "👍"})).status_code == 409
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        fetched = await page(api, cid)
        assert (await same.put(reaction, json={"emoji": "👍"})).status_code == 404
        assert (await api.put(reaction, json={"emoji": "filler"})).status_code == 400
        result = await response_json(api.put(reaction, json={"emoji": "👍"}))
        assert result == await response_json(api.put(reaction, json={"emoji": "👍"}))
        assert (await page(api, cid, after=fetched["after"]))["items"][-1]["reaction"] == "👍"
        assert (await response_json(api.put(reaction, json={"emoji": None})))["reaction"] is None
        await response_json(send(api, cid, "Explain that answer", "second", reply_to=assistant))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        history = await page(api, cid)
        assert history["items"][-2]["quote"] == {"id": assistant, "kind": "assistant", "text": "FRESH-QUOTE-TEXT"}
        assert history["items"][-1]["text"] == "This reply used the quoted answer"
        await response_json(api.post(f"/conversations/{cid}/clear"))
        assert (await api.put(reaction, json={"emoji": "👍"})).status_code == 404



async def test_model_profiles_upgrade_legacy_and_route_the_next_turn(repos, tmp_path, model_service):
    endpoint, observed = model_service
    default = ScriptedModelAdapter([result_step("Deployment fallback must remain unused")])
    system = build(tmp_path, repos, default, endpoint)
    records = "/me/model/profiles"
    saved_keys = ("fixture-key-only-legacy", "fixture-key-only-A", "fixture-key-only-B")
    async with system.lifespan(), clients(system) as (api, peer, outsider):
        vault = system.personal_models
        nonce = os.urandom(12)
        old_data = {"base_url": endpoint, "model": "previous", "api_key": saved_keys[0]}
        old_envelope = nonce + vault.cipher.encrypt(nonce, json.dumps(old_data).encode(), vault._owner(ACTOR))
        await system.dialogue.store.profile(ACTOR, {"model_envelope": old_envelope})
        original = await response_json(api.get(records))
        assert original == {"enabled": True, "active_id": "legacy", "selection_required": False,
                            "items": [{"id": "legacy", "name": "原有配置", "base_url": endpoint,
                                       "model": "previous", "api_key_mask": "••••••••"}]}
        assert (await system.dialogue.store.profile(ACTOR))["model_envelope"] == old_envelope

        await asyncio.gather(*(response_json(api.post(records, json={
            "name": label, "base_url": endpoint, "model": model, "api_key": key,
        })) for label, model, key in (("A", "actor-a", saved_keys[1]), ("B", "actor-b", saved_keys[2]))))
        profiles = await response_json(api.get(records))
        assert len(profiles["items"]) == 3 and profiles["active_id"] == "legacy"
        assert not any(key in json.dumps(profiles) for key in saved_keys)
        ids = {row["name"]: row["id"] for row in profiles["items"]}
        a, b = (f"{records}/{ids[name]}" for name in ("A", "B"))
        retained = await response_json(api.patch(b, json={"base_url": endpoint + "/", "model": "actor-b-edited"}))
        assert retained["active_id"] == "legacy" and not observed
        assert (await api.patch(b, json={"base_url": "https://different.invalid/v1"})).status_code == 400
        assert (await api.patch(a, json={"name": saved_keys[2]})).status_code == 400
        assert (await api.patch(a, json={"model": saved_keys[2]})).status_code == 400
        assert (await response_json(api.post("/me/model/list", json={"profile_id": ids["B"], "base_url": endpoint}))) == {
            "items": ["actor-b"]}
        assert observed[-1][1] == "Bearer " + saved_keys[2]
        for other in (peer, outsider):
            assert (await response_json(other.get(records)))["items"] == []
            assert (await other.post(f"{b}/activate")).status_code == 404
            assert (await other.post(f"{b}/check")).status_code == 404
            assert (await other.delete(b)).status_code == 404
            assert (await other.post("/me/model/list", json={"profile_id": ids["B"], "base_url": endpoint,
                                                            "api_key": saved_keys[1]})).status_code == 404
        assert len(observed) == 1

        assert (await response_json(api.post(f"{a}/activate")))["active_id"] == ids["A"]
        assert (await response_json(api.post(f"{b}/check")))["ok"]
        assert observed[-1][1] == "Bearer " + saved_keys[2]
        ordinary = (await response_json(api.post("/conversations", json={"title": "profile test"})))["id"]
        await response_json(send(api, ordinary, "Send to the first provider", "profile-a"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert observed[-1][1] == "Bearer " + saved_keys[1] and observed[-1][2]["model"] == "actor-a"
        await response_json(api.post(f"{b}/activate"))
        dara = (await response_json(api.get("/conversations/dara")))["id"]
        await response_json(send(api, dara, "Send to the second provider", "profile-b"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert observed[-1][1] == "Bearer " + saved_keys[2] and observed[-1][2]["model"] == "actor-b-edited"
        ciphertext = (await system.dialogue.store.profile(ACTOR))["model_envelope"]
        assert not any(key.encode() in ciphertext for key in saved_keys)
    if hasattr(repos, "engine"):
        await repos.engine.dispose()
    restarted = build(tmp_path, repos, default, endpoint)
    async with restarted.lifespan(), clients(restarted) as (api, _, _):
        assert (await response_json(api.get(records)))["active_id"] == ids["B"]
        assert (await response_json(api.get("/me/model")))["model"] == "actor-b-edited"
        await response_json(api.put("/me/model", json={"base_url": endpoint, "model": "profile-b-legacy-update"}))
        assert len((await response_json(api.get(records)))["items"]) == 3
        assert (await response_json(api.get("/me/model")))["model"] == "profile-b-legacy-update"
        await response_json(api.delete("/me/model"))
        after_clear = await response_json(api.get(records))
        assert {item["id"] for item in after_clear["items"]} == {"legacy", ids["A"]}
        assert after_clear["active_id"] is None and after_clear["selection_required"]
        await response_json(api.post(f"{a}/activate"))
        assert (await response_json(api.delete(a)))["selection_required"]
        calls = len(observed)
        await response_json(send(api, dara, "This turn must not fall through to the deployment model", "blocked"))
        assert (await restarted.worker().run_once()).status is TaskStatus.FAILED
        assert len(observed) == calls
        await response_json(api.delete(f"{records}/legacy"))
        empty = await response_json(api.get(records))
        assert empty["items"] == [] and empty["active_id"] is None and empty["selection_required"]
        first = await response_json(api.post(records, json={"name": "New", "base_url": endpoint,
                                                             "model": "actor-a", "api_key": saved_keys[1]}))
        assert first["active_id"] == first["items"][0]["id"] and not first["selection_required"]


async def test_model_profiles_never_resolve_a_saved_key_as_a_hostname(repos, tmp_path, model_service, monkeypatch):
    endpoint, observed = model_service
    model_key = "fixture-key-only-A"
    records = "/me/model/profiles"
    system = build(tmp_path, repos, ScriptedModelAdapter([]), endpoint)
    calls = []

    async def dns(url):
        calls.append(url.host)

    monkeypatch.setattr("harness.runtime.models.personal.resolve_address", dns)
    async with system.lifespan(), clients(system) as (api, _, _):
        first = await response_json(api.post(records, json={"name": "A", "base_url": endpoint,
                                                           "model": "actor-a", "api_key": model_key}))
        target = f"https://{model_key}.example.invalid/v1"
        second = await api.post(records, json={"name": "B", "base_url": target, "model": "actor-b",
                                               "api_key": "fixture-key-only-B"})
        assert second.status_code == 400 and model_key.lower() not in second.text.lower()
        assert (await api.patch(f'{records}/{first["active_id"]}', json={"base_url": target,
                                                                        "api_key": "fixture-key-only-B"})).status_code == 400
        assert (await api.post("/me/model/list", json={"base_url": target, "api_key": "fixture-key-only-B"})).status_code == 400
        assert not calls and not observed

async def test_legacy_update_conflicts_with_concurrent_activation(repos, tmp_path, model_service, monkeypatch):
    endpoint, observed = model_service
    system = build(tmp_path, repos, ScriptedModelAdapter([]), endpoint)
    records = "/me/model/profiles"
    async with system.lifespan(), clients(system) as (api, _, _):
        for label in ("A", "B"):
            portfolio = await response_json(api.post(records, json={"name": label, "base_url": endpoint,
                "model": f"actor-{label.lower()}", "api_key": f"fixture-key-only-{label}"}))
        ids = {row["name"]: row["id"] for row in portfolio["items"]}
        verified = asyncio.Event()
        resume = asyncio.Event()

        async def pause_after_verification(*_):
            verified.set()
            await asyncio.wait_for(resume.wait(), timeout=5)

        monkeypatch.setattr(system.personal_models, "_verify_address", pause_after_verification)
        editing = asyncio.create_task(api.put("/me/model", json={"base_url": endpoint, "model": "stale edit",
                                                               "api_key": "fixture-new-explicit-key"}))
        try:
            await asyncio.wait_for(verified.wait(), timeout=5)
            assert (await response_json(api.post(f'{records}/{ids["B"]}/activate')))["active_id"] == ids["B"]
        finally:
            resume.set()
            stale = await editing
        assert stale.status_code == 409
        current = await response_json(api.get(records))
        assert current["active_id"] == ids["B"]
        assert {row["model"] for row in current["items"]} == {"actor-a", "actor-b"}
        assert not observed

async def test_model_key_rotation_conflicts_with_concurrent_destination_edit(repos, tmp_path, model_service, monkeypatch):
    endpoint, observed = model_service
    other_destination = "https://other-provider.example.invalid/v1"
    system = build(tmp_path, repos, ScriptedModelAdapter([]), endpoint)
    records = "/me/model/profiles"
    async with system.lifespan(), clients(system) as (api, _, _):
        first = await response_json(api.post(records, json={"name": "A", "base_url": endpoint,
            "model": "actor-a", "api_key": "fixture-key-only-A"}))
        profile = f'{records}/{first["active_id"]}'
        read_old = asyncio.Event()
        resume = asyncio.Event()
        state = system.personal_models._state

        async def validated_without_external_dns(url):
            assert str(url) == other_destination
            return "192.0.2.1"

        async def pause_after_read(actor):
            saved = await state(actor)
            if not read_old.is_set():
                read_old.set()
                await asyncio.wait_for(resume.wait(), timeout=5)
            return saved

        monkeypatch.setattr("harness.runtime.models.personal.resolve_address", validated_without_external_dns)
        monkeypatch.setattr(system.personal_models, "_state", pause_after_read)
        rotating = asyncio.create_task(api.patch(profile, json={"api_key": "fixture-old-url-rotation"}))
        try:
            await asyncio.wait_for(read_old.wait(), timeout=5)
            newer = await response_json(api.patch(profile, json={"base_url": other_destination,
                                                                "api_key": "fixture-key-new-address"}))
            assert newer["items"][0]["base_url"] == other_destination
        finally:
            resume.set()
            stale = await rotating
        assert stale.status_code == 409
        assert (await state(ACTOR)).selected()["api_key"] == "fixture-key-new-address"
        assert not observed


async def test_personal_picture_turn_sends_pixels_only_to_active_actor_model(repos, tmp_path, model_service, monkeypatch):
    from io import BytesIO
    from PIL import Image

    monkeypatch.setenv("DARAOS_HARNESS_VISION_ENABLED", "1")
    endpoint, observed = model_service
    system = build(tmp_path, repos, ScriptedModelAdapter(), endpoint)

    async def enabled(api):
        skills = await response_json(api.get("/dialogue/skills"))
        return next(row["enabled"] for row in skills["items"] if row["id"] == "image_read")

    async with system.lifespan(), clients(system) as (api, peer, _):
        assert not await enabled(api)
        await response_json(api.put("/me/model", json={"base_url": endpoint, "model": "vision", "api_key": "fixture-only"}))
        assert await enabled(api) and not await enabled(peer)
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        buf = BytesIO()
        Image.new("RGB", (25, 40), "green").save(buf, format="PNG")
        photo = await response_json(api.post(f"/conversations/{cid}/attachments", params={"filename": "snap.png"},
                                            headers={"Idempotency-Key": "snap"}, content=buf.getvalue()))
        assert not observed
        await response_json(send(api, cid, "请解读这张图片。", "snap-msg", skills=["image_read"], attachment_ids=[photo["id"]]))
        result = await system.worker().run_once()
        assert result.status is TaskStatus.SUCCEEDED
        _, _, payload = observed[0]
        assert "data:image/png;base64," in str(payload["messages"])
        assert "base64" not in str(await page(api, cid))
