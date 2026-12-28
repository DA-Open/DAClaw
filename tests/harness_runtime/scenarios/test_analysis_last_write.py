"""Controlled decisions on the real SQL, request-building, write and verification paths."""

import sqlite3

import pytest

from harness.contracts import TaskStatus, Usage
from harness.runtime import context_sizes
from harness.runtime.models import ModelConfig, OpenAIChatAdapter, OpenAIResponsesAdapter, result_step, tool_step

from .test_analysis_output_contracts import analysis_artifact, run_analysis
from .test_analysis_planning import _plan
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("mode", ["follow", "ignore", "uncited"])
async def test_six_turn_write_before_submit(tmp_path, mode):
    source = tmp_path / "parcels.sqlite"
    db = sqlite3.connect(source)
    try:
        db.executescript("""
            CREATE TABLE parcels (id INTEGER, depot TEXT, fee INTEGER);
            INSERT INTO parcels VALUES (1,'Bay',11),(2,'Oak',23);
            CREATE TABLE scans (id INTEGER);
            INSERT INTO scans VALUES (1),(1),(2);
        """)
    finally:
        db.close()

    responses = OpenAIResponsesAdapter(ModelConfig(provider="openai", model="test"), client=object())
    chat = OpenAIChatAdapter(ModelConfig(provider="openai", model="test"), client=object())
    first_tools = []
    choices = []

    def query(sql):
        return tool_step(("data.query", {"sql": sql}))

    def start(ctx):
        request = responses.build_request(ctx)
        assert "tool_choice" not in request
        first_tools.extend(request["tools"])
        return tool_step(("data.connect", {"path": str(source), "name": "pkg"}))

    def join(ctx):
        assert "tool_choice" not in responses.build_request(ctx)
        return query("SELECT SUM(p.fee) AS fees FROM pkg p JOIN pkg_scans s ON p.id=s.id")

    def decide(ctx):
        assert ctx.remaining_budget.model_calls == 2 and len(query_refs(ctx)) == 3
        assert "JOIN grain review:" in tool_texts(ctx)[-1]
        request = responses.build_request(ctx)
        assert request["tools"] == first_tools
        choices.append(request.get("tool_choice"))
        if not choices[-1] or mode == "ignore":
            return query("SELECT id, COUNT(*) AS scans FROM pkg_scans GROUP BY id")
        assert choices[-1] == {"type": "function", "name": "artifacts_write"}
        assert chat.build_request(ctx)["tool_choice"] == {"type": "function", "function": {"name": "artifacts_write"}}
        assert "artifacts.write" in _plan(ctx) and "unverified" in _plan(ctx)
        assert "Resolve the grain warning" not in _plan(ctx)
        assert "| Oak |" in tool_texts(ctx)[1] and "| Bay |" in tool_texts(ctx)[2]
        refs = "\n".join(query_refs(ctx)[:2])
        extra = " The total is 999 USD." if mode == "uncited" else ""
        return tool_step(("artifacts.write", {
            "name": "analysis", "media_type": "text/markdown",
            "content": "## Question\nCompare fees.\n## Answer\nHighest Oak. Lowest Bay. "
                       "Scanned fees unverified due to repeated matches." + extra + f"\n## Evidence\n{refs}",
        }))

    def submit(ctx):
        request = responses.build_request(ctx)
        assert [tool["name"] for tool in request["tools"]] == ["submit_result"]
        assert "tool_choice" not in request
        if not any("wrote artifact 'analysis'" in t for t in tool_texts(ctx)):
            return result_step("No artifact.")
        return result_step("Partial findings attached.", {"analysis": written_artifact(ctx)}, query_refs(ctx)[:2])

    script = [start, query("SELECT depot FROM pkg ORDER BY fee DESC LIMIT 1"),
              query("SELECT depot FROM pkg ORDER BY fee LIMIT 1"), join, decide, submit]
    task, verdict, _ = await run_analysis(tmp_path, source, script, required=["analysis"], model_calls=6,
                                          goal="Find the highest fee depot; the lowest; sum scanned parcel fees.")
    print(mode, choices, task.status, task.usage, [(c.id, c.status) for c in verdict.checks])
    assert task.usage.model_calls == 6 and task.usage.tool_calls == 5
    assert task.status == (TaskStatus.SUCCEEDED if mode == "follow" else TaskStatus.FAILED)
    assert choices[0]
    if mode == "uncited":
        assert any(c.id == "report_numbers" and c.status == "failed" for c in verdict.checks)


async def test_write_leaves_a_repair_before_the_submission_only_turn(tmp_path):
    source = tmp_path / "jobs.csv"
    source.write_text("site,minutes\nElm,9\nPear,5\n", encoding="utf8")

    def draft(ctx):
        assert ctx.remaining_budget.model_calls == 3 and ctx.tool_choice is None
        assert "leave one repair" in _plan(ctx)
        name, args = analysis_artifact(ctx)
        return tool_step((name, dict(args, content=args["content"].replace("The query was run.", "Time {{peak}}."),
                                     number_refs=[{"query_ref": query_refs(ctx)[-1], "row": 0, "column": "minutes",
                                                   "label": "peak", "period": "last week"}])))

    def repair(ctx):
        assert ctx.remaining_budget.model_calls == 2
        assert ctx.tool_choice == "artifacts.write"
        assert "period_mismatch" in tool_texts(ctx)[-1]
        name, args = analysis_artifact(ctx)
        return tool_step((name, dict(args, content=args["content"].replace(
            "The query was run.", "Elm took longest and Pear took least time."))))

    script = [tool_step(("data.connect", {"path": str(source), "name": "jobs"})),
              tool_step(("data.query", {"sql": "SELECT 'current' AS period, site, minutes FROM jobs ORDER BY minutes DESC"})),
              draft, repair,
              lambda ctx: result_step("Ranking attached.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]
    task, _, _ = await run_analysis(tmp_path, source, script, goal="Identify the slowest site. Identify the fastest.",
                                    required=["analysis"], model_calls=5)
    assert task.status == TaskStatus.SUCCEEDED, task.error
    assert task.usage.model_calls == 5 and task.usage.tool_calls == 4


async def test_fixed_last_turn_with_little_token_room_preserves_submission(tmp_path):
    source = tmp_path / "grades.csv"
    source.write_text("item,score\nA,8\n", encoding="utf-8")

    def query(ctx):
        submit = [t for t in ctx.tool_specs if t.name == "submit_result"]
        work = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
        finish = context_sizes.measure(ctx.messages, submit).est_tokens
        output = ctx.remaining_budget.total_tokens - 2 * work - finish - 1600
        assert 0 < output <= 12000
        return tool_step(("data.query", {"sql": "SELECT item, score FROM grades"})).model_copy(
            update={"usage": Usage(input_tokens=work, output_tokens=output)})

    def write(ctx):
        assert ctx.remaining_budget.model_calls == 2 and ctx.tool_choice is None
        assert ctx.messages[-1].get("kind") == "budget_reminder"
        assert "Write supported results and state gaps" in ctx.messages[-1]["content"]
        return tool_step(analysis_artifact(ctx))

    script = [tool_step(("data.connect", {"path": str(source), "name": "grades"})), query, write,
              lambda ctx: result_step("Table attached.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]
    task, _, _ = await run_analysis(tmp_path, source, script, goal="List items; show scores.",
                                    required=["analysis"], model_calls=4, total_tokens=24000)
    assert task.status == TaskStatus.SUCCEEDED, task.error
    assert task.usage.model_calls == 4 and task.usage.total_tokens <= 24000
