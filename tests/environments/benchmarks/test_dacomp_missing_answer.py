"""Replay malformed analysis artifacts only from their private, bound Markdown."""
import json
import re

import pytest

from environments.benchmarks.harness_product import demo
from environments.benchmarks.harness_product.dacomp_diagnostics import DraftTrace, replay
from environments.benchmarks.harness_product.dacomp_trajectory import DACompCase
from environments.benchmarks.harness_product.inputs import Case
from environments.benchmarks.harness_product.product import run_case
from harness.contracts import Usage
from harness.runtime.models import tool_step


@pytest.mark.asyncio
async def test_missing_answer_keeps_bound_artifact_after_budget_stop(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_PENGUINE_KEY", "private-key-canary")

    def write(ctx):
        alias, = re.findall(r"\{\{cell:(q[a-f0-9]{12}):", demo.tool_text(ctx))
        ref, = re.findall(r"(?m)^query_ref: (\S+)", demo.tool_text(ctx))
        line = "Seats {{cell:" + alias + ":0:2}}.\n"
        body = "## Question\nSeat count?\n## Overview\n" + line * 5 + "## Evidence\n" + ref
        step = tool_step(("artifacts.write", {"name": "analysis", "content": body}), text="private-message-canary")
        step.message.update(reasoning="private-reasoning-canary", native={"reasoning_content": "private-key-canary"})
        return step.model_copy(update={"usage": Usage(model_calls=1, output_tokens=500,
                                input_tokens=ctx.remaining_budget.total_tokens - 550)})

    class Script(DACompCase):
        def script(self, steps):
            self.model.focus_report_edits = True
            self.model.reserve_long_drafts()
            super().script([steps[0], tool_step(("data.query", {"sql": "SELECT * FROM ledger"})), write])

    trial = tmp_path / "trial"
    trial.mkdir()
    case = Case("dacomp-da", "seats", "Report seats.", data=(("seats.csv", b"period,seats\nApril,25\n"),))
    result = await run_case(case, trial / "product", max_calls=6, retries=0, url=None,
                            model_name="fixture", token_budget=140_000, case_cls=Script)
    assert result["status"] == "failed" and result["report"] is None
    assert not list(trial.rglob("runtime-*")) and not list(trial.rglob("*.json"))
    snapshot, = (tmp_path / "trial.private-diagnostics").glob("*.json")
    raw = snapshot.read_text(encoding="utf8")
    assert "-canary" not in raw and "reasoning_content" not in raw
    data = json.loads(raw)
    assert not data["terminal"]["submitted"] and not data["terminal"]["final_verdict"]
    assert data["terminal"]["error"]["code"] == "budget_exhausted"
    draft, = data["drafts"]
    assert draft["stats"]["review"] == "answer_section" and draft["stats"]["cells_bound"] == 5
    assert draft["answer"] == "" and not draft["positions"]
    markdown = draft["markdown"]
    assert markdown.count("25<!-- da-ref:") == 5 and "{{cell:" not in markdown
    assert [p["line"] for p in draft["markdown_positions"] if p["source"]] == [4, 5, 6, 7, 8]
    assert "## Overview" not in json.dumps(result)
    row, = await replay(data)
    assert row["matches"] and row["stage"] == "preflight" and row["actual"]["code"] == "answer_section"
    draft["markdown"] = markdown.replace("## Overview", "## Answer")
    row, = await replay(data)
    assert not row["matches"] and row["actual"] is None


@pytest.mark.asyncio
async def test_old_empty_answer_is_not_a_match():
    preflight = dict(code="invalid_reference", line=None, column=None)
    draft = dict(turn=15, stats=dict(review="answer_section", saved=True, cells_bound=5),
                 answer="", positions=[], preflight=preflight)
    row, = await replay({"drafts": [draft]})
    assert row["matches"] is None and row["actual"] is None and row["expected"] == preflight
    assert row["observed_review"] == "answer_section" and row["unavailable"] == "missing_original_markdown"


@pytest.mark.asyncio
async def test_pending_rejections_replay_with_scope_without_repeating_original(tmp_path):
    fragments = []

    def write(text):
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def initial(ctx):
        ref, = re.findall(r"(?m)^query_ref: (\S+)", demo.tool_text(ctx))
        fragments.append("1|{{cell:" + ref + ":0:2}}")
        return write("## Question\nCount?\n## Answer\nKeep these words.\nSeats {{cell:" + ref + ":9:2}}.")

    def wrong_position(ctx):
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        step = write(header + "\n2" + fragments[0][1:])
        return step.model_copy(update={"usage": Usage(model_calls=1, output_tokens=500,
                                input_tokens=ctx.remaining_budget.total_tokens - 550)})

    class Script(DACompCase):
        def script(self, steps):
            self.model.focus_report_edits = True
            self.model.reserve_long_drafts()
            super().script([steps[0], tool_step(("data.query", {"sql": "SELECT * FROM ledger"})), initial,
                            lambda _: write(fragments[0]), lambda _: write("{{repair:old}}\n" + fragments[0]),
                            wrong_position])

    trial = tmp_path / "trial"
    trial.mkdir()
    case = Case("dacomp-da", "seats", "Report seats.", data=(("seats.csv", b"period,seats\nApril,25\n"),))
    result = await run_case(case, trial / "product", max_calls=9, retries=0, url=None,
                            model_name="fixture", token_budget=240_000, case_cls=Script)
    assert result["status"] == "failed" and result["report"] is None
    snapshot, = (tmp_path / "trial.private-diagnostics").glob("*.json")
    raw = snapshot.read_text(encoding="utf8")
    assert raw.count("Keep these words.") == 1
    data = json.loads(raw)
    rows = await replay(data)
    assert [r["actual"]["code"] for r in rows] == [
        "cell_preview", "repair_incomplete", "repair_base", "repair_position"]
    assert all(r["matches"] for r in rows)
    _, fragment, base, position = data["drafts"]
    assert fragment["pending"] and "pending" not in base and "pending" not in position
    assert base["repair_scope"] == position["repair_scope"] and base["repair_scope"]["indices"] == [1]
    fragment["attempt"] = "## Answer\nA complete replacement."
    position["attempt"] = position["attempt"].replace("\n2|", "\n1|")
    base.pop("repair_scope")
    _, changed, old, corrected = await replay(data)
    assert changed["matches"] is False and corrected["matches"] is False
    assert old["matches"] is None and old["unavailable"] == "missing_repair_scope"


@pytest.mark.asyncio
async def test_explicit_absence_of_pending_report_is_replayable(tmp_path):
    trace = DraftTrace(tmp_path)
    trace.observe([], 1)
    stats = dict(rejected="repair_base")
    text = "{{repair:unknown}}\n1|{{cell:q111111111111:0:2}}"
    trace.write("t", stats, text, [])
    trace.rejected(stats, text, None, None, None)
    assert trace.drafts[0]["repair_scope"] is None
    row, = await replay({"task": "t", "drafts": trace.drafts})
    assert row["matches"] and row["actual"]["code"] == "repair_base"
