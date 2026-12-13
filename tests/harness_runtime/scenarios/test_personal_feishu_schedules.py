"""The installed-account policy exercises only explicitly armed personal schedules."""
from base64 import urlsafe_b64encode
from datetime import datetime, timedelta
import json
import re
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import inspect, text

from harness.api import account
from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import AgentRole
from harness.runtime.models import ScriptedModelAdapter
from harness.storage.migrate import run as migrate
from harness.storage.postgres import PgRepositories
from harness.storage.scheduled_tasks import TaskSpec
from harness.tools.connectors import feishu
from harness.tools.connectors.feishu_account import FeishuAccountClient
from scripts.harness.desktop_local_runtime import _spec

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, response_json
from .test_scheduled_tasks import BASE, NOW, WEB, TestAdapter, TestPage, run_list


pytestmark = pytest.mark.asyncio
BOTS = "/me/feishu/bots"
APP_ID = "cli_personalfixture"
APP_SECRET = "synthetic-feishu-app-secret"
RECIPIENT = "ou_desktopfixture"


class PrivatePeer:
    def __init__(self):
        self.verifications = []
        self.requests = []
        self.delivered = {}
        self.drop_reply = False
        self.after_token = None

    async def response(self, request):
        assert request.url.host == "open.feishu.cn"
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            assert json.loads(request.content) == {"app_id": APP_ID, "app_secret": APP_SECRET}
            if self.after_token:
                callback, self.after_token = self.after_token, None
                await callback()
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "fixture-token"})
        assert request.headers["Authorization"] == "Bearer fixture-token"
        if request.url.path == "/open-apis/bot/v3/info":
            return httpx.Response(200, json={"code": 0, "bot": {"app_name": "合成机器人", "activate_status": 2}})
        assert request.url.path == "/open-apis/im/v1/messages"
        assert request.url.params["receive_id_type"] == "open_id"
        body = json.loads(request.content)
        assert body["receive_id"] == RECIPIENT and body["msg_type"] == "text"
        text = json.loads(body["content"])["text"]
        if code := re.search(r"验证码：(\d{6})", text):
            self.verifications.append(code[1])
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "fixture-verification"}})
        operation = body["uuid"]
        self.requests.append(operation)
        self.delivered.setdefault(operation, text)
        if self.drop_reply:
            self.drop_reply = False
            raise httpx.ReadTimeout("fixture reply lost", request=request)
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "fixture-" + operation}})

    def mock(self, monkeypatch):
        transport = httpx.MockTransport(self.response)

        def client(**kwargs):
            return httpx.AsyncClient(transport=transport, **kwargs)

        monkeypatch.setattr(feishu, "httpx", SimpleNamespace(AsyncClient=client, RequestError=httpx.RequestError))
        return FeishuAccountClient(transport=transport)


def running_system(tmp_path, repos, clock, page, account_client):
    config = HarnessConfig(artifact_root=tmp_path / "artifacts", data_version_root=tmp_path / "versions",
                           actor_model_key=urlsafe_b64encode(b"s" * 32).decode(), feishu_personal_schedules=True)
    policy = _spec(ACTOR, "fixture-desktop-token", config.data_version_root)
    system = build_system(config, ScriptedModelAdapter([]), repos=repos, policy_spec=policy, clock=clock)
    system.feishu_bots.client = account_client
    system.feishu_bots.clock = lambda: clock().timestamp()
    system.scheduler.scheduled_tasks.models = TestAdapter()
    system.scheduler.scheduled_tasks.reader = page.read
    return system


async def add_verify(api, other, peer):
    payload = {"app_id": APP_ID, "app_secret": APP_SECRET, "recipient": RECIPIENT}
    assert (await other.post(BOTS, json=payload)).status_code != 200
    assert (await api.post(BOTS, json=payload | {"recipient": "chat_id:oc_group"})).status_code != 200
    rows = await response_json(api.post(BOTS, json=payload))
    bot, = rows["items"]
    url = f"{BOTS}/{bot['id']}"
    assert not bot["verified"] and not bot["selected"]
    assert rows["scheduled_delivery_status"] == "needs_verified_bot"
    assert rows["private_chat_status"] == "not_enabled"
    code, = peer.verifications
    assert (await other.post(url + "/verify", json={"code": code})).status_code != 200
    rows = await response_json(api.post(url + "/verify", json={"code": code}))
    assert rows["selected_id"] == bot["id"] and rows["items"][0]["verified"]
    assert rows["scheduled_delivery_status"] == "ready"
    assert not any(value in json.dumps(rows) for value in (APP_SECRET, RECIPIENT, "fixture-token"))
    return url


def once(clock, minutes):
    return WEB | {"schedule": {"kind": "once", "timezone": "Asia/Shanghai",
                               "at": (clock() + timedelta(minutes=minutes)).isoformat()}}


async def test_desktop_verified_private_schedule_persists_and_never_arms_old_rules(repos, tmp_path, monkeypatch):
    clock, page, peer = Clock(NOW), TestPage(), PrivatePeer()
    monkeypatch.setattr(account, "utcnow", clock)
    account_client = peer.mock(monkeypatch)
    system = running_system(tmp_path, repos, clock, page, account_client)
    async with system.lifespan(), clients(system) as (api, other, _):
        system.scheduler._heartbeat()
        empty = await response_json(api.get(BOTS))
        assert empty["enabled"] and empty["items"] == [] and empty["scheduled_delivery_status"] == "needs_verified_bot"
        assert not system.config.feishu_auto_dispatch and system.scheduler.dispatch_pending is None
        assert "feishu.send_message" in system.policy.disabled_tools
        assert (await api.post(BASE, json=once(clock, 10))).status_code == 409
        assert not peer.requests

        old = await system.scheduled_tasks.create(ACTOR, TaskSpec.model_validate(once(clock, 5)), clock(),
                                                  baseline={"digest": "old", "sample": "旧页面"})
        bot = await add_verify(api, other, peer)
        superseded = await response_json(api.post(BASE, json=once(clock, 9)))
        original_route = await system.feishu_bots.selected(ACTOR)
        await response_json(api.post(bot + "/disconnect"))
        await response_json(api.post(bot + "/select"))
        replacement_route = await system.feishu_bots.selected(ACTOR)
        assert replacement_route["selected_since"] == original_route["selected_since"]
        assert replacement_route["selection_generation"] != original_route["selection_generation"]
        started = await response_json(api.post(BASE, json=once(clock, 10)))
        assert started["feishu_confirmation"]
        assert (await other.get(f"{BASE}/{started['id']}/runs")).status_code == 404
        assert APP_SECRET.encode() not in (await system.dialogue.store.profile(ACTOR))["feishu_envelope"]
        await system.scheduler.scheduled_tasks.tick()
        assert not peer.requests

    restored = running_system(tmp_path, repos, clock, page, account_client)
    async with restored.lifespan(), clients(restored) as (api, other, _):
        page.text = "合成页面版本已更新"
        clock.advance(301)
        await restored.scheduler.scheduled_tasks.tick()
        [blocked] = (await run_list(api, old["id"]))["items"]
        assert blocked["delivery"] == {"web": "recorded", "feishu": "suppressed"}
        assert not peer.requests

        clock.advance(240)
        await restored.scheduler.scheduled_tasks.tick()
        [expired_route] = (await run_list(api, superseded["id"]))["items"]
        assert expired_route["delivery"] == {"web": "recorded", "feishu": "suppressed"}
        assert not peer.requests

        clock.advance(60)
        await restored.scheduler.scheduled_tasks.tick()
        [complete] = (await run_list(api, started["id"]))["items"]
        assert complete["delivery"] == {"web": "recorded", "feishu": "succeeded"}
        assert len(peer.requests) == len(peer.delivered) == 1
        assert "合成页面版本已更新" in next(iter(peer.delivered.values()))
        history = await response_json(api.get("/me/feishu/deliveries"))
        assert any(item["status"] == "succeeded" for item in history["items"])
        assert all(item["id"] != complete["id"] for item in (await response_json(other.get("/me/feishu/deliveries")))["items"])


async def test_disconnect_and_pause_fence_a_scheduled_send_and_retry(repos, tmp_path, monkeypatch):
    clock, page, peer = Clock(NOW), TestPage(), PrivatePeer()
    monkeypatch.setattr(account, "utcnow", clock)
    system = running_system(tmp_path, repos, clock, page, peer.mock(monkeypatch))
    async with system.lifespan(), clients(system) as (api, other, _):
        system.scheduler._heartbeat()
        bot = await add_verify(api, other, peer)
        runner = system.scheduler.scheduled_tasks
        rule = await response_json(api.post(BASE, json=WEB))
        rule_id = rule["id"]
        assert datetime.fromisoformat(rule["next_run_at"]) == clock() + timedelta(minutes=15)
        await runner.tick()
        assert not (await run_list(api, rule_id))["items"]
        clock.advance(901)
        await runner.tick()
        page.text = "第二版"
        peer.drop_reply = True
        clock.advance(900)
        await runner.tick()
        assert (await run_list(api, rule_id))["items"][0]["delivery"]["feishu"] == "unknown"
        clock.advance(61)
        await runner.tick()
        assert (await run_list(api, rule_id))["items"][0]["delivery"]["feishu"] == "succeeded"
        first, replay = peer.requests
        assert first == replay and len(peer.delivered) == 1

        async def disconnect_before_post():
            await response_json(api.post(bot + "/disconnect"))

        page.text = "第三版"
        clock.advance(840)
        peer.after_token = disconnect_before_post
        await runner.tick()
        assert (await run_list(api, rule_id))["items"][0]["delivery"]["feishu"] == "suppressed"
        assert peer.requests == [first, replay]
        assert (await response_json(api.get(BOTS)))["scheduled_delivery_status"] == "needs_verified_bot"

        clock.advance(901)
        page.text = "断开期间已到期的页面"
        await response_json(api.post(bot + "/select"))
        await runner.tick()
        assert (await run_list(api, rule_id))["items"][0]["delivery"]["feishu"] == "suppressed"
        assert peer.requests == [first, replay]

        await response_json(api.patch(f"{BASE}/{rule_id}", json={"paused": True}))
        clock.advance(1800)
        resumed = await response_json(api.patch(f"{BASE}/{rule_id}", json={"paused": False, "delivery": WEB["delivery"]}))
        assert datetime.fromisoformat(resumed["next_run_at"]) == clock() + timedelta(minutes=15)
        assert resumed["feishu_confirmation"] != rule["feishu_confirmation"]
        await runner.tick()
        assert peer.requests == [first, replay]
        clock.advance(901)
        await runner.tick()
        clock.advance(901)
        page.text = "重新确认后的未来版本"
        await runner.tick()
        assert (await run_list(api, rule_id))["items"][0]["delivery"]["feishu"] == "succeeded"
        assert len(peer.requests) == 3 and len(peer.delivered) == 2
        await response_json(api.delete(bot))
        assert (await response_json(api.get(BOTS)))["items"] == []


@pytest.mark.integration
async def test_feishu_schedule_migration_leaves_old_rules_unarmed(pg_dsn):
    store = PgRepositories.from_dsn(pg_dsn)
    identity = "scheduled-p6a-migration-fixture"
    try:
        await migrate(store.engine, "downgrade", "0024")
        async with store.engine.begin() as connection:
            await connection.execute(text("""
                INSERT INTO scheduled_task_rules
                    (id, scope_id, actor_id, spec, status, created_at, updated_at, lease_until, ordinal, seen)
                VALUES (:id, 'fixture', 'fixture', CAST(:spec AS jsonb), 'enabled', now(), now(), now(), 0, '[]')
            """), {"id": identity, "spec": '{"delivery":{"feishu":true}}'})
        await migrate(store.engine, "upgrade", "0025")
        async with store.engine.begin() as connection:
            spec, pin = (await connection.execute(text("""
                SELECT spec, feishu_authorization FROM scheduled_task_rules WHERE id = :id
            """), {"id": identity})).one()
        assert spec == {"delivery": {"feishu": True}} and pin is None
        await migrate(store.engine, "downgrade", "0024")
        async with store.engine.connect() as connection:
            columns = await connection.run_sync(lambda sync: inspect(sync).get_columns("scheduled_task_rules"))
            original = (await connection.execute(text("SELECT spec FROM scheduled_task_rules WHERE id = :id"),
                                                 {"id": identity})).scalar_one()
        assert "feishu_authorization" not in {column["name"] for column in columns} and original == spec
    finally:
        try:
            await migrate(store.engine, "upgrade", "head")
            async with store.engine.begin() as connection:
                await connection.execute(text("DELETE FROM scheduled_task_rules WHERE id = :id"), {"id": identity})
        finally:
            await store.close()
