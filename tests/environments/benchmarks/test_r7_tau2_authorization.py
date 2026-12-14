import pytest

from environments.benchmarks.harness_product.extended_tau2_live import dara_decider
from harness.runtime.models import ScriptedModelAdapter, result_step


@pytest.mark.asyncio
async def test_neutral_choice_guidance_leaves_tau2_user_and_judge_independent():
    contexts = []

    def capture(context):
        contexts.append(context)
        return result_step("Fixture response")

    decide = dara_decider(ScriptedModelAdapter([capture] * 3))
    for role in ("agent", "user", "judge"):
        view = {
            "role": role, "tools": [], "response_schema": None,
            "messages": [{"role": "system", "content": f"Native {role} policy"},
                         {"role": "user", "content": "Please keep the current state."}],
        }
        assert await decide(view) == {"text": "Fixture response"}
    agent, user, judge = contexts
    assert agent.messages[0]["content"] == "Native agent policy"
    assert "available options neutrally" in agent.messages[1]["content"]
    assert "keep the current state as settled" in agent.messages[1]["content"]
    assert agent.messages[-1] == user.messages[-1] == judge.messages[-1]
    assert [message["content"] for message in user.messages[:-1]] == ["Native user policy"]
    assert [message["content"] for message in judge.messages[:-1]] == ["Native judge policy"]
