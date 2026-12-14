import asyncio
from collections import Counter
from io import StringIO
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product.personal_live import NativeBudgetExhausted, _call
from environments.benchmarks.harness_product.personal_live_native import _BudgetStop, _halo_checkpoints, _request
from harness.contracts import TaskStatus
from harness.proactive_progress import observation_key, terminal_state, verified_terminal_task


@pytest.mark.asyncio
@pytest.mark.parametrize("callback_cap", [True, False])
async def test_native_budget_denial_sends_stop_instead_of_model_reply(callback_cap):
    readers = asyncio.StreamReader()
    request = {"type": "turn", "role": "observe", "messages": [{"role": "user", "content": "New event"}]}
    readers.feed_data(json.dumps(request).encode() + b"\n")
    readers.feed_eof()
    replies = []
    reached_provider_guard = []

    async def finish():
        return 0

    async def deny(view):
        reached_provider_guard.append(view)
        raise NativeBudgetExhausted("combined model call budget exhausted")

    child = SimpleNamespace(stdout=readers, stdin=SimpleNamespace(write=replies.append, drain=finish), wait=finish)
    counts = Counter(observe=int(callback_cap))
    audit = StringIO()
    assert await _call(child, {"observe": deny}, audit, 1, counts) == 0
    assert reached_provider_guard == ([] if callback_cap else [request])
    assert counts["observe"] == 1
    assert [json.loads(reply) for reply in replies] == [{"stop": "model_call_budget"}]
    assert json.loads(audit.getvalue())["outcome"] == "budget_stop"


def test_native_budget_signal_exits_model_error_retries(monkeypatch):
    monkeypatch.setattr("sys.stdin", StringIO('{"stop":"model_call_budget"}\n'))
    with pytest.raises(_BudgetStop) as denied:
        _request(StringIO(), "user", [{"role": "user", "content": "Visible turn"}])
    assert denied.value.role == "user"


def test_terminal_progress_requires_receipts_and_keeps_oracle_failure():
    assert not verified_terminal_task(SimpleNamespace(status=TaskStatus.SUCCEEDED, result_ref=None))
    assert verified_terminal_task(SimpleNamespace(status=TaskStatus.SUCCEEDED, result_ref="artifact:verified"))
    assert terminal_state(("trace", "terminal"), {"trace": "digest"}) == {"state": "pending", "missing": ["terminal"]}
    evidence = {"trace": "digest", "terminal": "digest"}
    assert terminal_state(("trace", "terminal"), evidence)["state"] == "complete"
    assert terminal_state(("trace", "terminal"), evidence, rejected=True)["state"] == "failed"
    assert observation_key("observe", {"state": 1}) != observation_key("user", {"state": 1})
    assert observation_key("observe", {"state": 1}) != observation_key("observe", {"state": 2})


def test_halo_manifest_distinguishes_inspection_from_native_execution():
    inspected = {"decision": "final", "action_intensity": "L0", "inspection_trace": [{"private_form": 1}],
                 "execution_result": None}
    acted = {"decision": "final", "action_intensity": "L2", "inspection_trace": [],
             "execution_result": {"outcome": "applied"}}
    quiet, action = _halo_checkpoints([{"agent": inspected}, {"agent": acted}])
    assert quiet["checkpoint_index"] == 0 and quiet["inspection_sha256"] and quiet["execution_sha256"] is None
    assert action["checkpoint_index"] == 1 and action["execution_sha256"] and action["inspection_sha256"] is None
    assert "private_form" not in json.dumps(quiet)
