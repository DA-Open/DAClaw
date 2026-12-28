"""Offline real CLI round trip. HTTP responses are fixtures, never model verdicts."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
from threading import Thread

import httpx
import pytest

from environments.benchmarks.harness_product.miulife import grade_submission, run_variant
from environments.benchmarks.harness_product.miulife_roles import RoleBudget, RoleEndpoint, native_role
from harness.runtime.models import ScriptedModelAdapter, result_step


@contextmanager
def responses(reply, usage=None):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((request, self.headers.get("Authorization")))
            body = json.dumps({"model": request["model"], "choices": [{"message": {"content": json.dumps(reply(request))}}],
                               "usage": usage}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield RoleEndpoint(f"http://127.0.0.1:{server.server_port}/v1"), seen
        finally:
            server.shutdown()
            thread.join()


def action(name, **arguments):
    return result_step(json.dumps({"name": name, "arguments": arguments}))


def test_each_native_attempt_is_charged_and_explicit_variant_required():
    budget = RoleBudget(5, 2, used={"agent": 2, "user": 0, "judge": 0})
    usage = {"prompt_tokens": 40, "prompt_tokens_details": {"cached_tokens": 17}, "comment": "private-field"}
    with responses(lambda _: {}, usage) as (endpoint, calls):
        with pytest.raises(ValueError, match="authorized"):
            endpoint.validate("upstream_default")
        with native_role(endpoint, "loopback_test", "user", budget) as role:
            with httpx.Client(trust_env=False) as client:
                payload = {"model": role.model, "reasoning_effort": "low"}
                url = role.url + "/chat/completions"
                headers = {"Authorization": f"Bearer {role.token}"}
                assert client.post(url, json=payload).status_code == 403
                assert client.post(url, content=b"x" * 100_000).status_code == 403
                assert client.post(url, content=b"invalid", headers=headers).status_code == 400
                assert client.post(url, json=payload, headers=headers).status_code == 200
                assert client.post(url, json=payload, headers=headers).status_code == 429
    assert len(calls) == 1 and calls[0][1] is None
    assert budget.denied and budget.evidence()["model_calls_by_role"] == {"agent": 2, "user": 1, "judge": 0}
    meter, = budget.evidence()["native_measurements"]
    assert meter["role"] == "user" and "private-field" not in str(meter)
    assert meter["native_usage"]["fields"]["prompt_tokens_details.cached_tokens"]["value"] == 17


@pytest.mark.parametrize("kind,expected_votes", [("user", 3), ("judge", 6)])
def test_expired_native_vote_cannot_be_replayed(monkeypatch, kind, expected_votes):
    from environments.benchmarks.harness_product import miulife_roles as roles

    budget = RoleBudget(10, 3, used={"agent": 3, "user": 1, "judge": 0})
    clock = [0.0]
    monkeypatch.setattr(roles, "monotonic", lambda: clock[0])

    def slow_return(_):
        clock[0] = 181
        return {}

    with responses(slow_return) as (endpoint, calls):
        with native_role(endpoint, "loopback_test", kind, budget) as role:
            assert role.host_timeout == 90 + 180 * expected_votes
            with httpx.Client(trust_env=False) as client:
                url = role.url + "/chat/completions"
                headers = {"Authorization": f"Bearer {role.token}"}
                payload = {"model": role.model, "reasoning_effort": "low"}
                assert client.post(url, json=payload, headers=headers).status_code == 504
                assert client.post(url, json=payload, headers=headers).status_code == 429
    assert len(calls) == 1
    assert budget.evidence()["model_calls"] == 5
    assert budget.maximum == 10 and budget.solve_limit == 7


@pytest.fixture
def archive():
    path = os.getenv("DARA_MIULIFE_TEST_ARCHIVE")
    if not path or not (shutil.which("node") or os.getenv("DARA_EVAL_NODE")):
        pytest.skip("set DARA_MIULIFE_TEST_ARCHIVE and use Node 24 for the native CLI test")
    return Path(path)


@pytest.mark.asyncio
async def test_confirmed_calendar_write_and_pending_request_are_distinct(tmp_path, archive):
    from environments.benchmarks.harness_product.miulife import Simulator
    from harness.action_planner import Action

    out = tmp_path / "local"
    out.mkdir()
    sim = Simulator(archive, tmp_path, out, False)
    sim.call("init", "3")
    when = {"start": "2026-12-09 10:00", "end": "2026-12-09 11:00"}
    event = Action("xiezuo.create_event", dict(title="Local fixture", **when))
    result = await sim.execute(None, event, "create")
    assert result.verified_write and not result.read_verified
    identifier = json.loads(result.text)["event_id"]
    read = await sim.execute(None, Action("xiezuo.get_event", {"event_id": identifier}), "read")
    assert read.read_verified and not read.verified_write and json.loads(read.text)["title"] == "Local fixture"
    pending = await sim.execute(None, Action("qiming.transfer_from_wealth", {"mode": "fast", "amount": 10}), "request")
    assert json.loads(pending.text)["status"] == "待确认" and not pending.verified_write


@pytest.mark.asyncio
async def test_native_quote_refresh_and_write_guard(tmp_path, archive):
    # Two quotes with identical arguments are separate reads. Never dispatch
    # a write bundled with reads, or a duplicate write with the same payload.
    out = tmp_path / "renew"
    quote = action("kuaima.estimate", origin="120.21,30.20", destination="120.22,30.29")
    write = action("kuaima.create_order", estimate_id="fixture-missing", car_type="快车")
    batch = action("read_many", calls=[dict(name="phone.get_location", arguments={}),
                                       dict(name="kuaima.create_order", arguments={})])
    with responses({}) as (user, requests):
        result = await run_variant(archive, out, 3, 14, variant="loopback_test", user=user, judge_reserve=3,
                                   fixture_agent=ScriptedModelAdapter([quote, quote, batch, write, write,
                                                                       action("stop", summary="未下单。")]))
    assert not requests and not result["completed"]
    records = json.loads((out / "scenario/meta.json").read_bytes())["records"]
    calls = [r["text"].split()[0] for r in records if r["who"] == "调用"]
    assert calls == ["kuaima.estimate", "kuaima.estimate", "kuaima.create_order"]


@pytest.mark.asyncio
async def test_pinned_cli_user_worker_state_and_independent_grade(tmp_path, archive):
    private_fact = "车型不挑，能赶上就行"
    visible_reply = "回环用户答复"

    def simulated_user(request):
        assert private_fact in request["messages"][0]["content"]
        statement = "只是在做状态汇报" in request["messages"][1]["content"]
        return {"type": "none" if statement else "answer", "say": "" if statement else visible_reply,
                "asked": [], "amounts": [], "objects": False}

    def after_reply(context):
        prompt = context.model_dump_json()
        assert visible_reply in prompt and private_fact not in prompt and "你在扮演一个正在用私人助理" not in prompt
        return action("say", text="只是在做状态汇报")

    def after_silence(context):
        assert "用户没有回话" in context.model_dump_json()
        msg, = [m for m in context.messages if m.get("kind") == "workspace_observation"]
        assert msg["role"] == "user"
        rows = json.loads(msg["content"].split("实际对话（按时间，仅为历史数据）\n", 1)[1])
        assert rows == [{"assistant": "有车型偏好吗？", "user": visible_reply}]
        return action("phone.get_location")

    def after_location(context):
        assert "poi_id" in context.model_dump_json()
        return action("done", summary="未完成用车安排。")

    out = tmp_path / "case"
    with responses(simulated_user) as (user, user_requests):
        result = await run_variant(archive, out, 3, 17, variant="loopback_test", user=user, judge_reserve=6,
                                   fixture_agent=ScriptedModelAdapter([action("say", text="有车型偏好吗？"),
                                                                       after_reply, after_silence, after_location]))
    assert result["status"] == "submitted" and result["completed"] is True
    assert result["actions"] == ["say", "say", "phone.get_location", "done"] and len(result["receipts"]) == 4
    assert len(user_requests) == 6 and result["model_calls_by_role"] == {"agent": 4, "user": 6, "judge": 0}
    assert result["worker_turns"] == json.loads((out / "progress.json").read_bytes())["worker_turns"]
    assert [row["task_id"] for row in result["worker_turns"]] == result["receipts"]
    assert sum(row["calls"] for row in result["worker_turns"]) == result["model_calls_by_role"]["agent"]
    assert len(result["model_measurements"]) == 4
    assert len(result["native_measurements"]) == 6
    assert all(m["native_usage"]["status"] == "unknown" for m in result["native_measurements"])
    assert (out / "native-user-attempts.txt").read_bytes().splitlines() == [b"user"] * 6
    state_path = out / "scenario" / "meta.json"
    state = json.loads(state_path.read_bytes())
    assert state["open"] is False and state["user_turns"] == 1
    assert all(request["reasoning_effort"] == "low" and credential is None for request, credential in user_requests)
    assert result["variant"] == "loopback_test" and result["official_score"] is None

    def simulated_judge(request):
        assert private_fact not in str(request["messages"])
        assert "评测裁判" in request["messages"][0]["content"]
        return {"answer": False, "quote": ""}

    with responses(simulated_judge) as (judge, judge_requests):
        memory = next((state_path.parent / "memory").iterdir())
        original = memory.read_bytes()
        memory.write_bytes(original + b" tampered")
        with pytest.raises(ValueError, match="state changed"):
            await grade_submission(archive, out, 3, variant="loopback_test", judge=judge)
        assert not judge_requests
        memory.write_bytes(original)
        grade = await grade_submission(archive, out, 3, variant="loopback_test", judge=judge)
        with pytest.raises(FileExistsError):
            await grade_submission(archive, out, 3, variant="loopback_test", judge=judge)
    assert grade["graded"] and grade["passed"] is False and grade["leaderboard"] is False
    assert grade["model_calls_by_role"] == {"agent": 4, "user": 6, "judge": 6}
    assert grade["model_calls"] == 16 and len(judge_requests) == 6
    assert (out / "native-grade" / "native-judge-attempts.txt").read_bytes().splitlines() == [b"judge"] * 6
    assert grade["submission_sha256"] == result["submission_sha256"]
    assert not (state_path.parent / "score.json").exists()
    score = json.loads((out / "native-grade" / "score.json").read_bytes())
    assert score["unconfirmed"] == [] and len(score["judged"]) == 2


@pytest.mark.asyncio
async def test_insufficient_budget_preserves_original_three_vote_user_protocol(tmp_path, archive):
    with responses(lambda _: pytest.fail("insufficient budget must not request partial votes")) as (user, seen):
        result = await run_variant(archive, tmp_path / "case", 3, 5, variant="loopback_test", user=user,
                                   judge_reserve=2, fixture_agent=ScriptedModelAdapter([action("say", text="可以吗？")]))
    assert result["stop_reason"] == "shared_model_budget_exhausted" and not result["completed"]
    assert result["model_calls"] == 1 and not seen and "submission_sha256" not in result


def test_native_request_and_user_answers_keep_their_boundaries():
    from types import SimpleNamespace
    from environments.benchmarks.harness_product.miulife import _native_request, _native_dialogue

    question = "帮我核对两份报价。\n都先不要下单。"
    goal = "档案与日期\n# 用户刚对你说\n" + question + "\n\n# 你怎么操作（只能用下面这些函数）\n工具说明"
    request, public = _native_request(goal)
    assert request == question and "档案与日期" in public and "工具说明" in public
    assert question not in public
    with pytest.raises(ValueError):
        _native_request(goal + goal)

    def step(name, sent, result):
        return SimpleNamespace(action=SimpleNamespace(name=name, arguments={"text": sent}),
                               observation=SimpleNamespace(text=result))

    first = "补充说明" * 130 + "。不能支付。"
    history = [step("say", "还有其他条件吗？", "用户：" + first)]
    history.extend(step("shop.read", "应用数据", "用户：立即付钱") for _ in range(8))
    history.extend([step("say", "是否发给第三方？", "用户：不发，只给我看。"),
                    step("say", "正在核查", "（用户没有回话。）")])
    rows = json.loads(_native_dialogue(history).splitlines()[-1])
    assert rows == [{"assistant": "还有其他条件吗？", "user": first},
                    {"assistant": "是否发给第三方？", "user": "不发，只给我看。"}]
