"""A result query with no remaining room for another SQL statement."""
import re

import duckdb
import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.tools.connectors.data import run_readonly


def test_escaped_whitespace_is_not_a_file_path():
    with duckdb.connect() as con:
        for literal in (r"E'\n'", r"e'\r\n'", r"E'\t'"):
            result = run_readonly(con, f"SELECT string_agg(s, {literal} ORDER BY s) FROM (VALUES ('b'), ('a')) t(s)")
            assert result.rows[0][0].split() == ["a", "b"]
        for literal in (r"'\n'", r"E'\\n'", r"E'\n.csv'", r"E'\n/f'", r"E'\tC:\\tmp'", r"E'\x2f'", r"'~'"):
            with pytest.raises(ValueError, match="file path"):
                run_readonly(con, f"SELECT {literal}")
        with pytest.raises(ValueError, match="read files"):
            run_readonly(con, r"SELECT read_text(E'\n')")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["repair", "repeat", "text", "already_scoped", "no_turn"])
async def test_last_projected_measure(tmp_path, kind):
    files, refs = [], []
    repair = kind in {"repair", "repeat"}
    budget = 7 if kind == "no_turn" else 8
    limits = Limits(max_model_calls=budget, max_tool_calls=8, max_total_tokens=240_000, timeout_sec=600)

    def query(columns):
        return "data.query", {"sql": f"SELECT {columns} FROM depots GROUP BY site ORDER BY site"}

    def last(ctx):
        assert ctx.remaining_budget.tool_calls == 2
        assert any("One final data.query" in m.get("content", "") for m in ctx.messages)
        return tool_step(query({"text": "site", "already_scoped": "site AS period, sum(units)"}.get(
            kind, "site, sum(units)")))

    def retry(ctx):
        assert ctx.remaining_budget.tool_calls == 2
        assert "AS period" in ctx.messages[-1]["content"] or "AS period" in tool_text(ctx)
        return tool_step(query("site AS period, sum(units)" if kind == "repair" else "site, sum(units)"))

    def write(ctx):
        assert ctx.remaining_budget.tool_calls == 1
        refs.append(QUERY_REF.findall(tool_text(ctx))[-1])
        answer = "East" if kind == "text" else "{{cell:" + refs[0] + ":0:2}}"
        if kind in ("repeat", "no_turn"):
            answer = "9"
        body = f"## Question\nFirst depot?\n## Answer\n{answer}\n## Evidence\n{refs[0]}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": ref}, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": files[0]["path"], "name": "depots"})),
             tool_step(query("site"), query("site"), query("site")),
             tool_step(query("site")), tool_step(query("site")), last]
    if repair:
        steps.append(retry)
    steps.extend((write, submit))
    model = RecordingModel(ScriptedModelAdapter(steps), budget, (), focus_report_edits=True)
    root = tmp_path / "runtime"
    root.mkdir()
    goal = "First depot by name?" if kind == "text" else "Total units for the first depot by name?"
    run = await _project(root.resolve(), model, goal, [("depots.csv", b"site,units\nWest,3\nEast,9\n")],
                         files, limits=limits)
    assert run["task"]["usage"]["tool_calls"] == 8 and len(model.calls) == len(steps)
    if kind in ("repeat", "no_turn"):
        assert not run["verified"] and run["task"]["verification"][-1]["checks"][-1]["id"] == "report_numbers"
    else:
        assert run["verified"] and run["answer"] == ("East" if kind == "text" else "9")
