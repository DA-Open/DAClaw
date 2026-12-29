"""Focused delivery can reuse only the query receipts selected in the saved Answer."""
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from environments.benchmarks.harness_product import demo
from environments.benchmarks.harness_product.dacomp_diagnostics import replay
from environments.benchmarks.harness_product.dacomp_trajectory import DACompCase
from environments.benchmarks.harness_product.inputs import Case
from environments.benchmarks.harness_product.native_data import _project
from environments.benchmarks.harness_product.product import RecordingModel
from environments.benchmarks.harness_product.product import run_case
from harness.contracts import Limits, Usage
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.runtime.analysis_cells import cited_queries
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from tests.environments.benchmarks.test_analysis_report_checks import _cell


def _fixture(keys):
    record = SimpleNamespace(columns=["period", "sessions"], series_numeric_columns=["sessions"],
                             csv_ref="data", sql="SELECT pos AS period, sessions FROM visits")
    table = QueryTable("retail", record, [[k, "8"] for k in keys])
    return SimpleNamespace(table=AsyncMock(return_value=table), use_columns=lambda *_: None,
                           valid_query_tables=AsyncMock(return_value=[table]))


def _table(keys):
    rows = [f"| {key} | {_cell(key, 'sessions', '8', i)} |" for i, key in enumerate(keys)]
    return "\n".join(["| period | sessions |", "|---|---|", *rows])


@pytest.mark.asyncio
async def test_integer_axis_uses_verified_keys_and_preserves_all_measurements():
    for keys in [["-2", "-1", "0", "1"], ["3", "2", "1"], ["rel -2", "rel -1", "rel 0"],
                 ["offset 0", "offset 1"]]:
        raw = _table(keys)
        evidence = _fixture(keys)
        assert await verify_numbers(evidence, raw) == ["retail"]
        for wrong in [raw.replace("| period |", "| margin |"), raw.replace("8<!--", "9<!--", 1),
                      raw.replace(f"| {keys[0]} |", f"| {keys[1]} |", 1), raw + "\nCost was 9.",
                      raw.replace(f"| {keys[0]} |", f"| {keys[0]} kg |", 1)]:
            with pytest.raises(AnalysisEvidenceError):
                await verify_numbers(evidence, wrong)
    for keys in [["-1", "-1", "0"], ["0", "2", "3"], ["17", "18"], ["1.4", "2.4"],
                 ["step 1", "offset 2"], ["rel -2", "rel 0"], ["cost 0", "cost 1"], ["step 1", "2"]]:
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(_fixture(keys), _table(keys))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cited", "compact", "invalid", "mixed", "wrong_value", "no_source", "foreign"])
async def test_submission_resolves_only_an_explicit_request_for_cited_queries(tmp_path, mode):
    refs = []

    def write(ctx):
        content = demo.tool_text(ctx)
        refs.extend(re.findall(r"(?m)^query_ref: (\S+)", content))
        assert len(refs) == 3
        cell = "{{cell:" + refs[1] + ":0:2}}"
        body = "Waiting time was " + cell + " minutes. The second reading was {{cell:" + refs[2] + ":1:2}} minutes."
        if mode == "wrong_value":
            marker = json.dumps(dict(query_ref=refs[1], column="wait_minutes", row=0, period="East", label="wait"))
            body = "Waiting time was 91<!-- da-ref: " + marker + " --> minutes."
        elif mode == "no_source":
            body = "The queue has been reviewed."
        step = tool_step(("artifacts.write", {"name": "analysis", "content":
                          "## Question\nQueues?\n## Answer\n" + body + "\n## Evidence\n" + refs[0]}),
                         text="earlier notes " * 1800 if mode == "compact" else "")
        if mode == "compact":
            step = step.model_copy(update={"usage": Usage(model_calls=1, output_tokens=900,
                                    input_tokens=ctx.remaining_budget.total_tokens - 12_900)})
        return step

    def submit(ctx):
        text = "\n".join(m["content"] for m in ctx.messages if m.get("content"))
        assert ("@cited" in text) == (mode != "no_source")
        if mode == "compact":
            note, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
            assert "@cited" in note and "earlier notes" not in text
            report = json.JSONDecoder().raw_decode(note.split("Artifact IDs: ", 1)[1])[0]["analysis"]
        else:
            report, = re.findall(r"wrote artifact 'analysis' as (art_\w+)", text)
        if mode == "foreign":
            report = "art_" + "d" * 32
        requested = {"invalid": ["not-a-query-id"], "mixed": ["@cited", refs[0]]}.get(mode, ["@cited"])
        return result_step("Waiting times reported.", {"analysis": report}, requested)

    class Worker(DACompCase):
        def script(self, steps):
            self.model.focus_report_edits = True
            self.model.reserve_long_drafts()
            sql = "SELECT period, wait_minutes FROM ledger ORDER BY period"
            super().script([steps[0], tool_step(("data.query", {"sql": "SELECT COUNT(*) AS total FROM ledger"}),
                                               ("data.query", {"sql": sql}),
                                               ("data.query", {"sql": sql + " DESC"})),
                            lambda ctx: tool_step(("artifacts.read", {"artifact_id": re.findall(
                                r"(?m)^query_ref: (\S+)", demo.tool_text(ctx))[0]})), write, submit])

    trial = tmp_path / "test"
    trial.mkdir()
    case = Case("dacomp-da", "dispatch", "Report queue times.", data=(
        ("queue.csv", b"period,wait_minutes\nEast,7\nWest,5\n"),))
    result = await run_case(case, trial / "product", max_calls=5, retries=0, url=None,
                            model_name="fixture", token_budget=140_000, case_cls=Worker)
    snapshot, = (tmp_path / "test.private-diagnostics").glob("*.json")
    data = json.loads(snapshot.read_bytes())
    outcome, = result["tasks"][0]["verification"]
    checks = {c["id"]: c for c in outcome["checks"]}
    assert (outcome["status"] == "passed") == (mode in ("cited", "compact"))
    if mode == "foreign":
        assert checks["query_evidence"]["status"] == "failed"
        assert "final" not in data["drafts"][-1]
        return
    if mode in ("cited", "compact", "wrong_value"):
        selected = refs[1:2] if mode == "wrong_value" else refs[1:]
        assert checks["query_evidence"]["evidence_refs"] == selected
        assert data["drafts"][-1]["final"]["sources"] == selected
        if mode == "wrong_value":
            assert checks["report_numbers"]["status"] == "failed"
    else:
        assert checks["query_evidence"]["status"] == "failed"
        assert data["drafts"][-1]["final"]["issue"]["code"] == "evidence_id"
    assert "not-a-query-id" not in snapshot.read_text(encoding="utf8")
    assert all(event["matches"] for event in await replay(data))


def test_one_unavailable_source_cannot_be_omitted_from_the_selection():
    first = _cell("East", "sessions", "3")
    second = first.replace('"retail"', '"unknown"')
    content = f"## Answer\n{first} and {second}\n## Evidence\nretail"
    assert not cited_queries(content, ["retail"])
    assert not cited_queries(content.replace('"unknown"', 'bad_json'), ["retail"])
    assert cited_queries(content, ["unknown", "extra", "retail"]) == ["retail", "unknown"]


@pytest.mark.asyncio
async def test_final_query_and_repeated_body_edits_keep_the_latest_author_context(tmp_path):
    paths, ids = [], []

    def calculate(ctx):
        reminder = "\n".join(x["content"] for x in ctx.messages if x.get("kind") == "budget_reminder")
        assert "requested comparisons" in reminder and ctx.remaining_budget.model_calls == 5
        return tool_step(("data.query", {"sql": "SELECT week AS period, COUNT(*) AS jobs, "
                          "SUM(wait_min) AS wait_minutes FROM queue GROUP BY 1 ORDER BY 1"}))

    def write(content):
        return tool_step(("artifacts.write", {"name": "analysis", "content": content}))

    def draft(ctx):
        ids.extend(re.findall(r"(?m)^query_ref: (\S+)", demo.tool_text(ctx)))
        assert len(ids) == 2
        return write("## Question\nDispatch review.\n## Answer\nInitial draft.\nBad: {{cell:" + ids[-1] +
                     ":0:9}}\nWaiting: 8\nJobs: 3\nPeak: 4\nOther: 3\n## Evidence\n" + ids[-1])

    def edit(ctx):
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        assert "Initial draft" in packet["complete_draft"] and packet["bad_cells"]
        return write("## Answer\nChecked queue totals.\nWaiting: 8\nJobs: 3\nPeak: 4\nOther: 3")

    def finish(ctx):
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        latest = packet["complete_draft"]
        assert "Checked queue totals." in latest and "Initial draft." not in latest
        assert "## Question\nDispatch review." in latest and latest.strip().endswith("## Evidence\n" + ids[-1])
        tab, = [q["table"] for q in packet["queries"] if q["ref"] == ids[-1]]
        return write("## Answer\nWait time and volume by week.\n" + tab)

    def submit(ctx):
        saved, = re.findall(r"wrote artifact 'analysis' as (art_\w+)", demo.tool_text(ctx))[-1:]
        assert "@cited" in ctx.model_dump_json()
        return result_step("Weekly totals reported.", {"analysis": saved}, ["@cited"])

    steps = [lambda _: tool_step(("data.connect", {"name": "queue", "path": paths[0]["path"]})),
             tool_step(("data.query", {"sql": "SELECT 'All' AS period, COUNT(*) AS jobs FROM queue"})),
             calculate, draft, edit, finish, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), len(steps), (), focus_report_edits=True)
    model.reserve_long_drafts()
    folder = tmp_path / "queue"
    folder.mkdir()
    limits = Limits(max_model_calls=7, max_tool_calls=9, max_total_tokens=160_000)
    outcome = await _project(folder.resolve(), model, "Report weekly jobs and total waiting times.",
                             [("queue.csv", b"week,wait_min\n-1,4\n-1,2\n0,7\n1,3\n")], paths, limits=limits)
    assert outcome["verified"], outcome["task"]["error"]
    assert "| -1 | 2 | 6 |" in outcome["answer"] and "| 0 | 1 | 7 |" in outcome["answer"]
    assert len(model.calls) == 7 and outcome["task"]["usage"]["tool_calls"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("fix", [True, False])
async def test_author_can_correct_invalid_receipts_once_without_rewriting_report(tmp_path, fix):
    paths, refs, saved = [], [], []

    def draft(ctx):
        refs.extend(re.findall(r"(?m)^query_ref: (\S+)", demo.tool_text(ctx)))
        assert len(refs) == 2
        body = ("## Question\nReview queues.\n## Answer\nLongest wait: {{cell:" + refs[0] +
                ":0:2}} minutes. Shortest wait: {{cell:" + refs[1] +
                ":0:2}} minutes.\n## Evidence\n" + "\n".join(refs))
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}),
                         text="old planning notes " * 1400)

    def submit(ctx):
        saved.extend(re.findall(r"wrote artifact 'analysis' as (art_\w+)", demo.tool_text(ctx)))
        assert len(saved) == 1
        choice = result_step("Queue report ready.", {"analysis": saved[0]}, ["q01", "q02"])
        # Enough for one receipt-only correction, too little to replay all of exploration.
        charge = Usage(model_calls=1, output_tokens=90, input_tokens=ctx.remaining_budget.total_tokens - 7590)
        return choice.model_copy(update={"usage": charge})

    def correct(ctx):
        assert [s.name for s in ctx.tool_specs] == ["submit_result"]
        text = "\n".join(m["content"] for m in ctx.messages if m.get("content"))
        assert saved[0] in text and "@cited" in text and "old planning notes" not in text
        return result_step("Queue report ready.", {"analysis": saved[0]}, ["@cited"] if fix else ["q01", "q02"])

    sql = "SELECT depot AS period, wait_minutes FROM queue ORDER BY wait_minutes "
    steps = [lambda _: tool_step(("data.connect", {"name": "queue", "path": paths[0]["path"]})),
             tool_step(("data.query", {"sql": sql + "DESC LIMIT 1"}),
                       ("data.query", {"sql": sql + "ASC LIMIT 1"})), draft, submit, correct]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 6, (), focus_report_edits=True)
    model.reserve_long_drafts()
    folder = tmp_path / "queue"
    folder.mkdir()
    limits = Limits(max_model_calls=6, max_tool_calls=7, max_total_tokens=130_000)
    out = await _project(folder.resolve(), model, "Report shortest and longest waits.",
                         [("queue.csv", b"depot,wait_minutes\nEast,7\nWest,5\n")], paths, limits=limits)
    assert len(model.calls) == 5 and out["task"]["usage"]["tool_calls"] == 4
    assert out["verified"] is fix
    if fix:
        assert "7 minutes" in out["answer"] and "5 minutes" in out["answer"]
    checks = {row["id"]: row for row in out["task"]["verification"][-1]["checks"]}
    assert checks["required_artifacts"]["evidence_refs"] == saved
    assert (checks["query_evidence"]["evidence_refs"] == refs) is fix
