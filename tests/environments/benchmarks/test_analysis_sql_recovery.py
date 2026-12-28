import asyncio
from dataclasses import replace
import json
import re

import duckdb

from environments.benchmarks.harness_product import demo
from environments.benchmarks.harness_product.inputs import normalize
from environments.benchmarks.harness_product.product import ProductCase, run_case
from harness.runtime import messages as msg
from harness.runtime.models import result_step, tool_step
from harness.runtime.runner import _compact_superseded_query_errors
from harness.tools.connectors.data import _check_select, _normalization_note


def test_duckdb_repair_feedback_and_unicode_normalization_warning():
    with duckdb.connect() as con:
        problem = _check_select(con, "SELECT 1 matched")
        assert "cannot parse sql" in problem and "explicit AS" in problem
        assert _check_select(con, "SELECT 1 AS matched") is None
        problem = _check_select(con, "SELECT '/unadmitted.csv' AS name")
        assert problem.startswith("sql may not name a file path")
    assert "non-Latin" in _normalization_note("SELECT regexp_replace(label, '[^a-z0-9]+', '', 'g') FROM admitted")
    assert not _normalization_note("SELECT lower(trim(label)) FROM admitted")


def test_path_rejection_locates_string_without_echoing_values():
    prefix = "WHERE category = '冷藏' AND batch = "
    query = "SELECT units FROM stock\n" + prefix + "'W7/box' AND note = 'T/1'"
    with duckdb.connect() as con:
        problem = _check_select(con, query)
        assert f"line 2, column {len(prefix) + 1}" in problem
        assert "W7" not in problem and "T/1" not in problem
        assert _check_select(con, "SELECT 'batch.csv' AS label").startswith("sql may not name a file path")
        assert _check_select(con, "SELECT '冷藏' AS category, 18 / 3 AS units") is None


def test_compaction_keeps_successful_query_and_unsolved_error_pairs():
    def pair(call_id, name, error=False):
        assistant = msg.Message(role="assistant", tool_calls=[msg.ToolCallPart(id=call_id, name=name)]).to_dict()
        return [assistant, msg.tool_result(call_id, name, call_id, is_error=error)]

    prefix = [msg.system("Instructions"), msg.user("Analyze the dataset")]
    before = [*prefix, *pair("superseded", "data.query", True), *pair("connect", "data.connect"),
              *pair("verified", "data.query"), *pair("unresolved", "data.query", True)]
    after = _compact_superseded_query_errors(before)
    assert after[:2] == prefix and before[2]["tool_calls"][0]["id"] == "superseded"
    assert [m["tool_call_id"] for m in after if m["role"] == "tool"] == ["connect", "verified", "unresolved"]
    assert after[-1]["kind"] == "superseded_query_history"
    assert _compact_superseded_query_errors(after) is None


def test_compress_complete_failed_sql_batches_only():
    def batch(keys, *, error):
        calls = [msg.ToolCallPart(id=key, name="data.query") for key in keys]
        return [msg.Message(role="assistant", tool_calls=calls).to_dict(),
                *(msg.tool_result(key, "data.query", key, is_error=error) for key in keys)]

    def plan(text):
        return msg.user(text, kind="analysis_plan")

    prefix = [msg.system("Rules"), msg.user("Do both analyses"), plan("Track both")]
    failed = batch("ab", error=True)
    verified = batch("cd", error=False)
    pending = batch("e", error=True)
    before = prefix + failed + [plan("Two retries")] + verified + [plan("Review")] + pending
    after = _compact_superseded_query_errors(before)
    assert after[:-1] == prefix + verified + [plan("Review")] + pending
    assert after[-1]["kind"] == "superseded_query_history"
    assert _compact_superseded_query_errors(after) is None
    assert _compact_superseded_query_errors(prefix + failed + batch("c", error=False)) is None
    for keep in (
        failed[:2], [failed[0], failed[2], failed[1]],
        [failed[0], failed[1], failed[2] | {"is_error": False}],
        [failed[0] | {"content": "[goals 1;2]"}, *failed[1:]],
        [failed[0], failed[1], failed[2] | {"name": "artifacts.write"}],
    ):
        assert _compact_superseded_query_errors(prefix + keep + verified) is None


def test_two_source_worker_recovers_and_exports_unicode_group_totals(tmp_path, monkeypatch):
    (tmp_path / "accounts.csv").write_text("account_id,label\n1,Αθήνα\n2,ΑΘΉΝΑ\n3,北京\n", encoding="utf-8")
    (tmp_path / "ledger.csv").write_text("entry_id,account_id,amount\n10,1,5\n11,2,7\n12,3,9\n", encoding="utf-8")
    case = replace(normalize("dacomp-da", {"task_id": "joined-data", "question": "Export totals by entity",
                                          "files": ["accounts.csv", "ledger.csv"]}, tmp_path), export_csv=True)

    def query(ctx):
        assert "explicit AS" in demo.tool_text(ctx)
        return tool_step(("data.query", {"sql": """
            WITH amounts AS (
                SELECT account_id, sum(amount) AS amount, count(*) AS entries FROM ledger GROUP BY account_id
            )
            SELECT 'All rows' AS period, lower(trim(a.label)) AS label, sum(b.amount) AS total, sum(b.entries) AS entries
            FROM accounts AS a JOIN amounts AS b USING (account_id) GROUP BY 1, 2 ORDER BY total DESC
        """}))

    def query_ref(ctx):
        return re.findall(r"^query_ref: (\S+)", demo.tool_text(ctx), re.M)[-1]

    def write(ctx, *, repair=False):
        if repair:
            feedback, = [message["content"] for message in ctx.messages if message.get("kind") == "analysis_preflight"]
            assert "Recheck CSV " in feedback and "data row 0 (zero-based), column 3 (one-based)" in feedback
        actual = re.search(r"\| All rows \| αθήνα \| (\d+) \|", demo.tool_text(ctx))[1]
        shown = actual if repair else str(int(actual) + 1)
        citation = json.dumps({"label": "top_total", "query_ref": query_ref(ctx), "column": "total", "row": 0,
                               "period": "All rows"})
        text = (f"## Question\nTotal by entity?\n## Answer\nThe leading total is {shown}<!-- da-ref: {citation} -->.\n"
                f"## Evidence\n{query_ref(ctx)}")
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": text}))

    def submit(ctx):
        report = re.findall(r"wrote artifact.+? as (art_[a-f0-9]+)", demo.tool_text(ctx))[-1]
        return result_step("Table ready.", {"analysis": report}, [query_ref(ctx)])

    paths = {}
    turn = ProductCase.turn

    async def capture_sources(self, endpoint, sources, retries):
        paths.update({item["name"]: item["path"] for item in sources})
        return await turn(self, endpoint, sources, retries)

    def script(case, path):
        connect = tool_step(("data.connect", {"path": paths["accounts.csv"], "name": "accounts"}),
                            ("data.connect", {"path": paths["ledger.csv"], "name": "ledger"}))
        return [connect, tool_step(("data.query", {"sql": "SELECT count(*) matched FROM ledger"})), query, write, submit,
                lambda ctx: write(ctx, repair=True), submit]

    monkeypatch.setattr(ProductCase, "turn", capture_sources)
    monkeypatch.setattr(demo, "analysis_steps", script)
    out = tmp_path / "run"
    result = asyncio.run(run_case(case, out, max_calls=8, retries=0, url=None, model_name="scripted", token_budget=60_000))
    assert result["status"] == "delivered", (result.get("runner_error"), result.get("tasks"))
    assert (out / "output.csv").read_text(encoding="utf-8").splitlines() == [
        "period,label,total,entries", "All rows,αθήνα,12,2", "All rows,北京,9,1",
    ]
