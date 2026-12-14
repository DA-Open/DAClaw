"""Keep PARE's confirmation rules with the observed agent and out of the user persona."""
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import interactive_generate, personal_live
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime.models import ScriptedModelAdapter, result_step


@pytest.mark.asyncio
async def test_stale_confirmation_guidance_is_only_on_the_observe_worker(tmp_path, monkeypatch):
    def user(context):
        assert context.messages == [
            {"role": "system", "content": "Independent user persona"},
            {"role": "system", "content": interactive_generate.PARE_FORMAT},
            {"role": "user", "content": "You are considering a proposal."},
        ]
        return result_step('Action: {"action":"some_user_action","action_input":{}}')

    def observer(context):
        assert context.task_id != "proactive-observe"
        native_rules, guidance, turn = context.messages[-3:]
        assert native_rules["content"] == "Native observer authority and tools"
        assert "previous confirmation is not active" in guidance["content"]
        assert "let the user decide on that new proposal" in guidance["content"]
        assert turn["content"] == "[ACCEPT] Please review my records."
        return result_step('Action: {"action":"new_proposal","action_input":{"content":"Please confirm."}}')

    models = iter(RecordingModel(ScriptedModelAdapter(entries), 2, ()) for entries in ([observer], [user], []))

    @asynccontextmanager
    async def offline(_cap):
        yield next(models)

    async def simulate(dataset, root, trial, *, callbacks, **kwargs):
        trial.mkdir()
        await callbacks["user"]({"role": "user", "messages": [
            {"role": "system", "content": "Independent user persona"},
            {"role": "user", "content": "You are considering a proposal."},
        ]})
        proposal = await callbacks["observe"]({"role": "observe", "messages": [
            {"role": "system", "content": "Native observer authority and tools"},
            {"role": "user", "content": "[ACCEPT] Please review my records."},
        ]})
        assert '"action":"new_proposal"' in proposal
        return {"trials_failed": 0}

    monkeypatch.setattr(interactive_generate, "formal_model", offline)
    monkeypatch.setattr(interactive_generate, "formal_config", lambda: SimpleNamespace(
        model="offline", reasoning_effort="low", api_key_env="fixture", api_key=lambda: None))
    monkeypatch.setattr(personal_live, "run_live", simulate)
    args = SimpleNamespace(dataset="pare", root=tmp_path, out=tmp_path / "results", repeat=1,
                           case="generic", max_calls=2, max_steps=5, native_python=None)
    assert await interactive_generate.execute(args)
