"""Exercise the real Worker and verifier, using only scripted author steps."""
import json
import re

import pytest

from environments.benchmarks.harness_product import demo
from environments.benchmarks.harness_product.dacomp_diagnostics import DraftTrace, point_outcome, replay
from environments.benchmarks.harness_product.dacomp_trajectory import DACompCase
from environments.benchmarks.harness_product.inputs import Case, normalize
from environments.benchmarks.harness_product.product import run_case
from harness.contracts import Usage
from harness.runtime.models import result_step, tool_step


@pytest.mark.asyncio
async def test_failed_draft_rechecks_after_product_cleanup(tmp_path):
    trial = tmp_path / "trial"
    trial.mkdir()
    case = normalize("dacomp-da", next(raw for _, raw in demo.cases(tmp_path) if raw.get("task_id") == "wrong-citation"),
                     tmp_path.resolve())
    result = await run_case(case, trial / "product", max_calls=4, retries=0, url=None,
                            model_name="fixture", token_budget=100_000, case_cls=DACompCase)
    assert result["status"] == "failed" and result["report"] is None
    assert not list(trial.rglob("runtime-*")) and not list(trial.rglob("*.json"))
    snapshot, = (tmp_path / "trial.private-diagnostics").glob("*.json")
    record = json.loads(snapshot.read_bytes())
    assert not any(word in snapshot.read_text(encoding="utf8") for word in (*demo.CANARIES, "reasoning_content"))
    draft, = record["drafts"]
    assert draft["positions"][0]["source"]["column"] == "seats"
    assert draft["final"]["status"] == "failed"
    assert draft["ref"] == record["turns"][-1]["submitted"]
    assert record["turns"][2]["visible_cells"] == 1
    assert draft["answer"] not in json.dumps(result)
    rows = await replay(record)
    assert rows and all(row["matches"] for row in rows)
    assert rows[-1]["actual"] == dict(code="number_value_mismatch", line=1, column=24)
    draft["answer"] = "x" + draft["answer"]
    assert not any(row["matches"] for row in await replay(record))


def test_visibility_and_point_use_are_separate(tmp_path):
    trace = DraftTrace(tmp_path)
    trace.observe([dict(kind="analysis_revision_excerpt", content='{"lines":[],"queries":[]}'),
                   dict(kind="analysis_draft_compression", content="Prefer N:C|{{cell:...}}"),
                   dict(role="assistant", content="PRIVATE-GOLD-CANARY")], 1)
    assert trace.turns[0]["point_instruction"] and "PRIVATE" not in str(trace.turns)
    assert point_outcome(False, [], {}, None) == "not_offered"
    assert point_outcome(True, [], {}, None) == "not_used"
    assert point_outcome(True, [[1, 2]], {"rejected": "revision_point"}, None) == "rejected"
    assert point_outcome(True, [[1, 2]], {"rejected": "revision_point_mismatch"}, None) == "binding_mismatch"
    assert point_outcome(True, [[1, 2]], {"point_citations": 1, "review": "unchecked"},
                         {"code": "period_mismatch"}) == "bound_still_invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["rejected", "bound_still_invalid", "not_used"])
async def test_worker_visible_and_executed_point_actions(tmp_path, action):
    queries = []

    def first(ctx):
        queries.extend(re.findall(r"(?m)^query_ref: (\S+)", demo.tool_text(ctx)))
        body = "## Question\nRate?\n## Answer\n2026-04: share 25% and margin 35%.\n## Evidence\n" + queries[0]
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}),
                         text="private deliberation " * 80)

    def amend(ctx):
        excerpt, = [m for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        packet = json.loads(excerpt["content"])
        col = packet["lines"][0]["uncited_columns"][0]
        header, = re.findall(r"\{\{revise:art_[a-f0-9]{32}\}\}", ctx.model_dump_json())
        change = f"1:{col}|" + "{{cell:" + queries[0] + ":0:2}}"
        if action == "rejected":
            change += " extra"
        if action == "not_used":
            change = "1|2026-04: share 25% and margin 35%."
        return tool_step(("artifacts.write", {"name": "analysis", "content": header + "\n" + change}))

    def submit(ctx):
        report = re.findall(r"wrote artifact 'analysis' as (art_\w+)", demo.tool_text(ctx))[-1]
        return result_step("Prepared.", {"analysis": report}, queries)

    class Script(DACompCase):
        def script(self, steps):
            self.model.focus_report_edits = True
            self.model.reserve_long_drafts()
            super().script([steps[0], tool_step(("data.query", {"sql": "SELECT * FROM ledger"})), first, amend, submit])

    trial = tmp_path / "trial"
    trial.mkdir()
    case = Case("dacomp-da", "rates", "Report April rates.",
                data=(("rates.csv", b"period,share_percent,margin_percent\n2026-04,25,35\n"),))
    result = await run_case(case, trial / "product", max_calls=5, retries=0, url=None,
                            model_name="fixture", token_budget=140_000, case_cls=Script)
    snapshot, = (tmp_path / "trial.private-diagnostics").glob("*.json")
    assert "private deliberation" not in snapshot.read_text(encoding="utf8")
    data = json.loads(snapshot.read_bytes())
    assert result["status"] == "failed" and not result.get("runner_error")
    assert len(data["drafts"]) == 2, data["turns"]
    first, second = data["drafts"]
    assert data["turns"][3]["point_instruction"]
    assert data["turns"][3]["visible_cells"] == 2
    assert first["preflight"] == dict(line=1, column=16, code="uncited_percentage:ambiguous_cell")
    assert second["point_outcome"] == action
    assert first["positions"][0]["unit"] == "%"
    if action == "bound_still_invalid":
        assert second["final"]["issue"]["column"] > first["preflight"]["column"]
    rows = await replay(data)
    assert len(rows) >= 2 and all(row["matches"] for row in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["binding", "preflight", "offline_only"])
async def test_budget_stopped_without_submission(tmp_path, stage):
    def write(ctx):
        ref, = re.findall(r"(?m)^query_ref: (\S+)", demo.tool_text(ctx))
        text = "2026-04: share 25% and margin 35%."
        if stage == "binding":
            alias, = re.findall(r"\{\{cell:(q[a-f0-9]{12}):", demo.tool_text(ctx))
            text = "2026-04: share {{cell:" + alias + ":5:2}} and margin {{cell:" + alias + ":0:9}}."
        body = "## Question\nRate?\n## Answer\n" + text + "\n## Evidence\n" + ref
        step = tool_step(("artifacts.write", {"name": "analysis", "content": body}))
        return step.model_copy(update={"usage": Usage(model_calls=1, output_tokens=500,
                                input_tokens=ctx.remaining_budget.total_tokens - 550)})

    class Script(DACompCase):
        def script(self, steps):
            self.model.focus_report_edits = True
            self.model.reserve_long_drafts()
            super().script([steps[0], tool_step(("data.query", {"sql": "SELECT * FROM ledger"})), write])

    trial = tmp_path / "trial"
    trial.mkdir()
    case = Case("dacomp-da", "rates", "Report April rates.",
                data=(("rates.csv", b"period,share_percent,margin_percent\n2026-04,25,35\n"),))
    result = await run_case(case, trial / "product", max_calls=4 if stage == "offline_only" else 6,
                            retries=0, url=None, model_name="fixture", token_budget=140_000, case_cls=Script)
    snapshot, = (tmp_path / "trial.private-diagnostics").glob("*.json")
    data = json.loads(snapshot.read_bytes())
    assert result["status"] == "failed" and result["report"] is None
    assert not data["terminal"]["submitted"] and not data["terminal"]["final_verdict"]
    assert data["terminal"]["error"]["code"] == "budget_exhausted"
    row, = await replay(data)
    assert row["stage"] == stage
    if stage == "binding":
        assert row["actual"]["bad_cells"] == [
            {"index": 1, "code": "cell_preview"}, {"index": 2, "code": "cell_coordinates"}]
    else:
        assert row["actual"] == dict(line=1, column=16, code="uncited_percentage:ambiguous_cell")
    assert row["matches"] is (None if stage == "offline_only" else True)


@pytest.mark.asyncio
async def test_truncated_batch_can_reach_output_limit_before_runner_rejects_it(tmp_path):
    class Script(DACompCase):
        def script(self, steps):
            def truncated(ctx):
                cap = self.model.adapter.max_tokens_seen[-1]
                step = tool_step(("data.query", {"sql": "SELECT * FROM ledger"}), text="query")
                step.message["native"] = {"finish_reason": "length"}
                if len(self.model.calls) == 3:
                    step.message["tool_calls"][0]["invalid"] = "incomplete arguments"
                    cost = 12302
                else:
                    cost = ctx.remaining_budget.total_tokens - cap - 50
                return step.model_copy(update={"usage": Usage(model_calls=1, output_tokens=cap, input_tokens=cost)})

            super().script([steps[0], tool_step(("data.query", {"sql": "SELECT * FROM ledger"})),
                            truncated, truncated])
            self.model.adapter.max_output_tokens = 8192
            self.model.focus_report_edits = True

    trial = tmp_path / "trial"
    trial.mkdir()
    case = Case("dacomp-da", "rates", "Report April rates.",
                data=(("rates.csv", b"period,share_percent\n2026-04,25\n"),))
    result = await run_case(case, trial / "product", max_calls=6, retries=0, url=None,
                            model_name="fixture", token_budget=140_000, case_cls=Script)
    assert not result.get("runner_error")
    _, first, rejected, accepted = result["model_inputs"]
    assert not first.get("output_limit_reached") and rejected["max_output_tokens"] == 8192
    assert all(call["finish_reason"] == "length" and call["output_limit_reached"] and
               len(call["messages_sha256"]) == 64 and "retryable_error" not in call for call in (rejected, accepted))
    kinds = [s["step_kind"] for s in result["tasks"][0]["steps"] if s["type"] == "model_call"]
    assert kinds == ["tool_calls", "tool_calls", None, "tool_calls"]
    assert result["model_errors_observed"] == 1


@pytest.mark.asyncio
async def test_replay_requires_receipt_and_runtime_disclosure_for_long_period(tmp_path):
    period = "Northwestern region | members from the previous cohort"

    def write(ctx):
        alias, = re.findall(r"\{\{cell:(q[a-f0-9]{12}):", demo.tool_text(ctx))
        ref, = re.findall(r"(?m)^query_ref: (\S+)", demo.tool_text(ctx))
        text = "Seats {{cell:" + alias + ":0:2}} and seats {{cell:" + alias + ":9:2}}."
        body = "## Question\nSeats?\n## Answer\n" + text + "\n## Evidence\n" + ref
        step = tool_step(("artifacts.write", {"name": "analysis", "content": body}))
        return step.model_copy(update={"usage": Usage(model_calls=1, output_tokens=500,
                                input_tokens=ctx.remaining_budget.total_tokens - 550)})

    class Script(DACompCase):
        def script(self, steps):
            self.model.focus_report_edits = True
            self.model.reserve_long_drafts()
            super().script([steps[0], tool_step(("data.query", {"sql": "SELECT * FROM ledger"})), write])

    trial = tmp_path / "trial"
    trial.mkdir()
    case = Case("dacomp-da", "rates", "Report seats.",
                data=(("rates.csv", f"period,seats\n{period},25\n".encode()),))
    result = await run_case(case, trial / "product", max_calls=6, retries=0, url=None,
                            model_name="fixture", token_budget=140_000, case_cls=Script)
    assert not result.get("runner_error")
    snapshot, = (tmp_path / "trial.private-diagnostics").glob("*.json")
    data = json.loads(snapshot.read_bytes())
    ref, = data["tables"]
    draft, = data["drafts"]
    assert data["turns"][-1]["visible_period_rows"] == {ref: ["0"]}
    assert data["turns"][-1]["visible_cells"] == 1
    table = data["tables"][ref]
    assert table["citation_periods"] == draft["full_periods"][ref] == {"0": period}
    row, = await replay(data)
    assert row["matches"] and row["actual"]["bad_cells"] == [{"index": 2, "code": "cell_preview"}]
    for obj, key in ((draft, "full_periods"), (table, "citation_periods")):
        previous = obj.pop(key)
        row, = await replay(data)
        assert not row["matches"] and row["actual"]["bad_cells"][0] == {"index": 1, "code": "cell_period"}
        obj[key] = previous
