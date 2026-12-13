"""Verified Feishu p2p events use the existing Dara conversation, Worker and outbox."""
import asyncio
from base64 import urlsafe_b64encode
from dataclasses import replace
import json

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import TaskStatus
from harness.feishu_socket import SocketMessage
from harness.personal.feishu_inbound import FeishuInbound
from harness.runtime.models import ScriptedModelAdapter, result_step
from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_account_feishu_bots import BASE, FakeFeishu
from .test_dialogue import clients, page, send
from .test_feishu_chat_sends import FakeProvider, RECIPIENT, SECRET, verify_bot
from .test_w4_http_ops import response_json

pytestmark = pytest.mark.asyncio


class Socket:
    def __init__(self):
        self.receive = None
        self.stopped = False

    async def run(self, app_id, app_secret, receive, *, on_state):
        assert app_id == "cli_fixture" and app_secret == SECRET
        self.receive = receive
        on_state("connected")
        try:
            await asyncio.Future()
        finally:
            self.stopped = True


def setup(tmp_path, repos, clock, model, *, enabled=True):
    settings = HarnessConfig(artifact_root=tmp_path / "artifacts", data_version_root=tmp_path / "versions",
        actor_model_key=urlsafe_b64encode(b"f" * 32).decode(), feishu_private_inbound=enabled)
    tokens = [{"scope_id": ACTOR.scope_id, "actor_id": ACTOR.actor_id, "personal_feishu": True,
               "feishu_recipient": "open_id:ou_deployment_placeholder"},
              {"scope_id": ACTOR.scope_id, "actor_id": "other-actor", "personal_feishu": True}]
    system = build_system(settings, model, repos=repos, policy_spec={"tokens": tokens, "users": {}}, clock=clock)
    system.feishu_bots.client = FakeFeishu()
    system.feishu_bots.clock = lambda: clock().timestamp()
    if system.dialogue.feishu_inbound:
        system.dialogue.feishu_inbound.socket = Socket()
    return system


def event(clock, *, message_id="om_input", text="上周已经约定的合成检验方式是什么？"):
    return SocketMessage(app_id="cli_fixture", event_id="evt_input", message_id=message_id, chat_id="oc_personal",
                         chat_type="p2p", message_type="text", sender_type="user", sender_open_id=RECIPIENT,
                         text=text, created_ms=int(clock().timestamp() * 1000))


async def tick(inbound):
    await inbound.tick()
    await asyncio.sleep(0)
    if inbound.processing:
        await asyncio.gather(*inbound.processing.values())


async def test_verified_private_text_enters_same_dara_and_sends_exactly_one_reply(tmp_path, repos, monkeypatch):
    clock = Clock()
    model = ScriptedModelAdapter([result_step("普通会话回复"), result_step("本人私聊合成回复"), result_step("网页续问回复")])
    provider = FakeProvider(monkeypatch)
    system = setup(tmp_path, repos, clock, model)
    inbound = system.dialogue.feishu_inbound
    async with system.lifespan(), clients(system) as (api, peer, other):
        target = await verify_bot(api, system.feishu_bots.client)
        assert (await peer.post(target + "/inbound", json={"enabled": True})).status_code == 404
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        await response_json(send(api, cid, "合成检验方式是先看原始数值。", "first-normal"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert (await response_json(api.get(BASE)))["private_chat_status"] == "not_enabled"
        old = event(clock, message_id="om_before_consent")
        clock.advance(2)
        activated = await response_json(api.post(target + "/inbound", json={"enabled": True}))
        assert activated["private_chat_status"] == "waiting"
        try:
            await tick(inbound)
            await tick(inbound)
            assert (await response_json(api.get(BASE)))["private_chat_status"] == "connected"
            same_store = FeishuInbound(system.dialogue, system.feishu_bots, system.dispatcher.connector, clock, Socket())
            await tick(same_store)
            assert same_store.socket.receive is None
            good = event(clock)
            for ignored in (old, replace(good, chat_type="group"), replace(good, sender_type="app"),
                            replace(good, sender_open_id="ou_cross_account"),
                            replace(good, app_id="cli_other")):
                assert await inbound.socket.receive(ignored)
            assert await asyncio.gather(inbound.socket.receive(good), inbound.socket.receive(good)) == [True, True]
            await tick(inbound)
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
            assert "原始数值" in str(model.calls[-1].messages)
            await tick(inbound)
            assert [json.loads(message["content"]) for message in provider.messages] == [{"text": "本人私聊合成回复"}]
            assert provider.messages[0]["receive_id"] == RECIPIENT
            rows = (await page(api, cid))["items"]
            assert [(row["text"], row.get("channel")) for row in rows if row.get("channel")] == [(good.text, "feishu")]
            assert (await page(peer, (await response_json(peer.get("/conversations/dara")))["id"]))["items"] == []
            assert (await other.get(f"/conversations/{cid}/messages")).status_code == 404
            await response_json(send(api, cid, "请继续刚才的合成检验方式。", "continued-web"))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
            assert good.text in str(model.calls[-1].messages)
            assert await inbound.socket.receive(good)
            await tick(inbound)
            assert len(provider.messages) == 1
        finally:
            await inbound.close()
        assert inbound.socket.stopped


async def test_inbound_opt_out_blocks_queued_turn_and_does_not_revive_old_event(tmp_path, repos, monkeypatch):
    clock = Clock()
    provider = FakeProvider(monkeypatch)
    model = ScriptedModelAdapter([result_step("不应执行的回复")])
    system = setup(tmp_path, repos, clock, model)
    inbound = system.dialogue.feishu_inbound
    async with system.lifespan(), clients(system) as (api, _, _):
        bot = await verify_bot(api, system.feishu_bots.client)
        await response_json(api.post(bot + "/inbound", json={"enabled": True}))
        try:
            await tick(inbound)
            old = event(clock)
            assert await inbound.socket.receive(old)
            await tick(inbound)
            await response_json(api.post(bot + "/disconnect"))
            await tick(inbound)
            assert inbound.socket.stopped
            assert (await system.worker().run_once()).status is TaskStatus.FAILED
            assert provider.messages == []
            clock.advance(2)
            await response_json(api.post(bot + "/select"))
            assert (await response_json(api.get(BASE)))["private_chat_status"] == "not_enabled"
            await response_json(api.post(bot + "/inbound", json={"enabled": True}))
            await tick(inbound)
            assert await inbound.socket.receive(old)
            await tick(inbound)
            assert not model.calls and provider.messages == []
        finally:
            await inbound.close()


async def test_inbound_cannot_infer_open_id_from_a_verified_email(tmp_path, repos):
    clock = Clock()
    system = setup(tmp_path, repos, clock, ScriptedModelAdapter([]))
    async with system.lifespan(), clients(system) as (api, _, _):
        state = await response_json(api.post(BASE, json={
            "app_id": "cli_fixture", "app_secret": SECRET, "recipient": "fixture@example.invalid",
        }))
        row = next(row for row in state["items"] if row["app_id"] == "cli_fixture")
        bot = BASE + "/" + row["id"]
        await response_json(api.post(bot + "/verify", json={"code": system.feishu_bots.client.messages[-1][1]}))
        refused = await api.post(bot + "/inbound", json={"enabled": True})
        assert refused.status_code == 409 and "Open ID" in refused.text
        assert (await response_json(api.get(BASE)))["private_chat_status"] == "not_enabled"


async def test_unknown_private_reply_is_durable_and_not_replayed_after_restart(tmp_path, repos, monkeypatch):
    clock = Clock()
    provider = FakeProvider(monkeypatch)
    provider.outcome = "unknown"
    model = ScriptedModelAdapter([result_step("合成问答已核验")])
    system = setup(tmp_path, repos, clock, model)
    inbound = system.dialogue.feishu_inbound
    async with system.lifespan(), clients(system) as (api, _, _):
        target = await verify_bot(api, system.feishu_bots.client)
        await response_json(api.post(target + "/inbound", json={"enabled": True}))
        message = event(clock)
        try:
            await tick(inbound)
            assert await inbound.socket.receive(message)
            await tick(inbound)
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
            await tick(inbound)
            assert len(provider.messages) == 1
            async with inbound.store.transaction() as tx:
                row, = await tx.rows("feishu_inbound", {"status": "unknown"})
            assert row["receipt_ref"] is None and row["text"] is None
        finally:
            await inbound.close()
        again = FeishuInbound(system.dialogue, system.feishu_bots, system.dispatcher.connector, clock, Socket())
        system.dialogue.feishu_inbound = again
        try:
            await tick(again)
            assert await again.socket.receive(message)
            await tick(again)
            assert len(model.calls) == len(provider.messages) == 1
        finally:
            await again.close()
