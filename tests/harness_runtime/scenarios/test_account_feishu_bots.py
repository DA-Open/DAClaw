"""Exercise the account API, encrypted persistence and verified recipient lifecycle."""

from base64 import urlsafe_b64encode
import json

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import InvalidTransition
from harness.personal.feishu_bots import FeishuBots
from harness.runtime.models import ScriptedModelAdapter
from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_w4_http_ops import response_json

pytestmark = pytest.mark.asyncio
BASE = "/me/feishu/bots"


class FakeFeishu:
    def __init__(self):
        self.messages = []
        self.reachable = True

    async def probe(self, app_id, app_secret):
        if not self.reachable:
            raise ConnectionError("飞书暂时不可用。")
        return "测试机器人"

    async def send_verification(self, app_id, app_secret, recipient, code, verification_id):
        self.messages.append((recipient, code, verification_id))


def setup(tmp_path, repos):
    config = HarnessConfig(artifact_root=tmp_path / "artifacts", data_version_root=tmp_path / "versions",
                           actor_model_key=urlsafe_b64encode(b"f" * 32).decode())
    policy = {"tokens": [{"scope_id": ACTOR.scope_id, "actor_id": ACTOR.actor_id,
                          "feishu_recipient": "open_id:ou_original"}], "users": {}}
    system = build_system(config, ScriptedModelAdapter([]), repos=repos, policy_spec=policy)
    service = FakeFeishu()
    system.feishu_bots.client = service
    return system, service


async def test_bot_lifecycle_and_isolation(tmp_path, repos):
    system, service = setup(tmp_path, repos)
    payload = {"app_id": "cli_second", "app_secret": "test-bot-credential", "open_id": "a@example.org"}
    async with system.lifespan(), clients(system) as (api, other, _):
        assert (await response_json(api.get(BASE)))["selected_id"] == "deployment"
        assert (await response_json(other.get(BASE)))["enabled"] is False
        assert (await other.post(BASE, json=payload)).status_code != 200
        rows = await response_json(api.post(BASE, json=payload))
        bot = next(b for b in rows["items"] if b["id"] != "deployment")
        url = f"{BASE}/{bot['id']}"
        recipient, code, _ = service.messages[0]
        assert recipient == "email:a@example.org" and len(service.messages) == 1
        assert not bot["verified"] and not bot["selected"]
        assert (await api.post(url + "/select")).status_code != 200
        assert (await other.post(url + "/verify", json={"code": code})).status_code != 200
        assert (await response_json(api.post(url + "/verify", json={"code": code})))["selected_id"] == bot["id"]
        envelope = (await system.dialogue.store.profile(ACTOR))["feishu_envelope"]
        assert payload["app_secret"].encode() not in envelope
        assert payload["app_secret"] not in json.dumps(rows) and payload["open_id"] not in json.dumps(rows)
        restored, _ = setup(tmp_path, repos)
        assert (await restored.feishu_bots.selected(ACTOR))["recipient"] == recipient
        assert (await response_json(api.post(url + "/disconnect")))["selected_id"] is None
        locked = FeishuBots(None, actor_bindings=system.feishu_bots.bindings, store=system.dialogue.store)
        with pytest.raises(InvalidTransition):
            await locked.selected(ACTOR)
        service.reachable = False
        assert (await api.post(url + "/select")).status_code != 200
        assert (await response_json(api.get(BASE)))["selected_id"] is None
        service.reachable = True
        assert (await response_json(api.post(url + "/select")))["selected_id"] == bot["id"]
        assert (await response_json(api.delete(BASE + "/deployment")))["selected_id"] == bot["id"]
        assert (await response_json(api.delete(url)))["items"] == []
        assert (await restored.feishu_bots.selected(ACTOR)) is None
        assert (await response_json(other.get(BASE)))["items"] == []
        assert len(service.messages) == 1


async def test_challenge_attempts_expiry_and_retry(tmp_path, repos):
    system, service = setup(tmp_path, repos)
    now = 1700000000
    system.feishu_bots.clock = lambda: now
    payload = {"app_id": "cli_second", "app_secret": "test-bot-credential", "recipient": "ou_personal"}
    async with system.lifespan(), clients(system) as (api, _, _other):
        rows = await response_json(api.post(BASE, json=payload))
        bot_id = next(b["id"] for b in rows["items"] if b["id"] != "deployment")
        url = f"{BASE}/{bot_id}"
        code = service.messages[-1][1]
        assert (await api.post(url + "/resend")).status_code != 200
        for _ in range(5):
            assert (await api.post(url + "/verify", json={"code": "111111" if code != "111111" else "222222"})).status_code != 200
        assert (await api.post(url + "/verify", json={"code": code})).status_code != 200
        now += 65
        await response_json(api.post(url + "/resend"))
        now += 601
        assert (await api.post(url + "/verify", json={"code": service.messages[-1][1]})).status_code != 200
        assert (await response_json(api.get(BASE)))["selected_id"] == "deployment"


async def test_upgrade_preserves_reminders_until_verified_and_requires_separate_inbound_consent(tmp_path, repos):
    from harness.personal.feishu_chat import verified_personal_feishu_route
    system, service = setup(tmp_path, repos)
    bots = system.feishu_bots
    bots.app_id = "cli_original"
    payload = {"app_id": bots.app_id, "app_secret": "fixture-bot-secret", "upgrade_deployment": True}
    async with system.lifespan(), clients(system) as (api, other, _):
        assert (await response_json(api.get(BASE)))["items"][0]["upgrade_available"]
        for rejected in (payload | {"app_id": "cli_wrong"}, payload | {"recipient": "ou_redirect"}):
            assert (await api.post(BASE, json=rejected)).status_code == 400
        assert (await other.post(BASE, json=payload)).status_code != 200
        assert not service.messages
        pending = await response_json(api.post(BASE, json=payload))
        assert pending["selected_id"] == "deployment"
        assert payload["app_secret"] not in json.dumps(pending) and "ou_original" not in json.dumps(pending)
        bot = next(item for item in pending["items"] if item["upgrade_pending"])
        recipient, code, _ = service.messages[0]
        assert recipient == "open_id:ou_original"
        verify = BASE + "/" + bot["id"] + "/verify"
        assert (await api.post(verify, json={"code": f"{(int(code)+1)%1000000:06d}"})).status_code == 400
        assert (await bots.selected(ACTOR))["id"] == "deployment"
        assert await verified_personal_feishu_route(bots, ACTOR) is None
        upgraded = await response_json(api.post(verify, json={"code": code}))
        active, = upgraded["items"]
        assert active["selected"] and active["verified"] and active["inbound_can_enable"]
        assert not active["inbound_enabled"] and not active["upgrade_pending"]
        assert await verified_personal_feishu_route(bots, ACTOR)
        await bots.set_inbound(ACTOR, active["id"], True)
        assert (await bots.selected(ACTOR))["inbound_generation"]
