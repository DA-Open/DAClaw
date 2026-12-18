from dataclasses import replace
from hashlib import sha256

import pytest

from harness.contracts import TaskStatus
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError
from harness.results.checkers.analysis_stack import StackSource, resolve_stack
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from tests.environments.benchmarks.test_r8_data_quality import ProductCase, demo, normalize, run_case
from ..fakes import ACTOR
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, written_artifact
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_r8_data_versions import api_client, connect, execute, make_system, submit, write_analysis
from .test_w5_da1_analysis import annotated, outlet
from .test_w6_s4b_memory import result as versioned_result


FILES = {
    "lake_west.csv": b"station,wet_mg\nBay,2000\nBay,2000\nDune,0\n",
    "lake_east.csv": b"station,wet_g\n",
}
REQUEST = ("把 lake_west 和 lake_east 两张表纵向拼接，保留合法重复行，空值保持空值。"
           "输出 input_file、station、weight；input_file 等于来源表名。"
           "lake_west 的 wet_mg 按 0.001 换算为克；lake_east 的 wet_g 已是克。")
SQL = ("SELECT 'lake_west' AS input_file, station, wet_mg * 0.001 AS weight FROM west_view "
       "UNION ALL SELECT 'lake_east', station, wet_g FROM east_view")
ALIASES = ["west_view", "east_view"]


@pytest.mark.asyncio
async def test_daily_upload_matches_evaluation_download_and_pinned_versions(tmp_path, monkeypatch):
    # Connect in reverse order. Query aliases intentionally differ from filenames.
    model = ScriptedModelAdapter()
    repos = InMemoryRepositories()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        attachments = []
        paths = {}
        for (name, content), alias in zip(FILES.items(), ALIASES):
            item = await response_json(api.post(f"/foreground/conversations/{cid}/attachments",
                                                params={"filename": name}, headers={"Idempotency-Key": alias}, content=content))
            row = await system.dialogue.store.lookup("attachments", item["id"])
            attachments.append(item["id"])
            paths[alias] = row["logical"]
        reversed_paths = dict(reversed(tuple(paths.items())))
        model._script.extend([connect(**reversed_paths), tool_step(("data.query", {"sql": SQL, "full_csv": True})),
                              write_analysis, lambda ctx: versioned_result(ctx, "recompute")])
        turn = await response_json(send(api, cid, REQUEST, "stack", mode="analysis", attachment_ids=attachments))
        done = await system.worker().run_once()
        assert done.task_id == turn["task_id"] and done.status is TaskStatus.SUCCEEDED, done.error
        ref, = query_refs(model.calls[-1])
        record = await response_json(api.get("/artifacts/" + ref))
        actual = (await api.get("/artifacts/" + record["csv_ref"])).raise_for_status().content
        assert record["stack_review"]["source_rows"] == {"west_view": 3, "east_view": 0}
        assert set(record["source_versions"].values()) == {sha256(blob).hexdigest() for blob in FILES.values()}

    for name, content in FILES.items():
        (tmp_path / name).write_bytes(content)
    case = replace(normalize("dacomp-da", {"task_id": "append-field-reports", "question": REQUEST,
                                          "files": list(FILES)}, tmp_path), export_csv=True)
    turn = ProductCase.turn
    deliver = ProductCase.deliver

    async def capture(self, endpoint, sources, retries):
        observed = {item["name"]: item["path"] for item in sources}
        paths.update({alias: observed[name] for name, alias in zip(FILES, ALIASES)})
        return await turn(self, endpoint, sources, retries)

    def script(case, path):
        return [connect(**dict(reversed(tuple(paths.items())))), tool_step(("data.query", {"sql": SQL, "full_csv": True})),
                write_analysis, submit]

    async def check_export_version(self, endpoint, link):
        published, report, text = await deliver(self, endpoint, link)
        registered = (await self.api.get("/artifacts/" + published["export"]["query_ref"])).raise_for_status().json()
        assert set(registered["source_versions"].values()) == set(record["source_versions"].values())
        return published, report, text

    monkeypatch.setattr(ProductCase, "turn", capture)
    monkeypatch.setattr(ProductCase, "deliver", check_export_version)
    monkeypatch.setattr(demo, "analysis_steps", script)
    out = tmp_path / "benchmark"
    receipt = await run_case(case, out, max_calls=4, retries=0, url=None, model_name="scripted", token_budget=55_000)
    assert receipt["status"] == "delivered", receipt["tasks"][-1]
    assert actual == (out / "output.csv").read_bytes() == (
        b"input_file,station,weight\nlake_west,Bay,2.000\nlake_west,Bay,2.000\nlake_west,Dune,0.000\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["distinct", "duplicate_rows", "unbound_parser", "swapped_labels"])
async def test_distinct_requires_user_intent_and_parser_proof(tmp_path, monkeypatch, variant):
    source1, source2 = tmp_path / "blue.csv", tmp_path / "yellow.csv"
    source1.write_bytes(b"bend,volume\nD,0\nD,0\n")
    source2.write_bytes(b"bend,volume\nD,0\nF,7\n")
    goal = "将 blue 和 yellow 两张表逐行追加，按整行去重。输出 bend、volume。"
    sql = "SELECT bend, volume FROM b UNION SELECT bend, volume FROM y"
    if variant == "duplicate_rows":
        sql = sql.replace("UNION", "UNION ALL")
    elif variant == "swapped_labels":
        goal = "将 blue 和 yellow 两张表逐行追加。输出 origin、bend、volume；origin 等于来源表名。"
        sql = "SELECT 'yellow' AS origin, bend, volume FROM b UNION ALL SELECT 'blue', bend, volume FROM y"
    elif variant == "unbound_parser":
        from harness.tools.connectors import data
        real_query = data.query_readonly

        async def missing_review(*args, **kwargs):
            response = await real_query(*args, **kwargs)
            for item in response:
                item.pop("stack_review", None)
            return response

        monkeypatch.setattr(data, "query_readonly", missing_review)
    model = ScriptedModelAdapter([connect(b=source1, y=source2), tool_step(("data.query", {"sql": sql})),
                                  write_analysis, submit])
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        task = await execute(api, system, [source1, source2], "distinct-rows", goal=goal)
        assert task.status is (TaskStatus.SUCCEEDED if variant == "distinct" else TaskStatus.FAILED), task.error
        verdict, = await repos.verifications.list_for_task(task.id)
        check = next(item for item in verdict.checks if item.id == "report_numbers")
        if variant == "unbound_parser":
            assert "parser_has_no_matching_review" in check.detail
        elif variant == "duplicate_rows":
            assert "extra_output_rows" in check.detail
        elif variant == "swapped_labels":
            assert "row_values_or_multiplicity" in check.detail


@pytest.mark.parametrize(("requirement", "reason"), [
    ("保留所有行，但也去重。", "confirm_duplicate_rule"),
    ("需要统一单位。", "confirm_units_and_conversion_factors"),
    ("按主体编号去重。", "confirm_duplicate_rule"),
])
def test_business_ambiguity_stops_rule_derivation(requirement, reason):
    sources = [StackSource(name, name + ".csv", ("identifier", "measure")) for name in ("blue", "yellow")]
    with pytest.raises(AnalysisEvidenceError, match=reason):
        resolve_stack("将两份输入逐行追加。" + requirement, sources)


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "expected"), [
    ("exact", None),
    ("explicit_rounded_cell", None),
    ("rounding", "rounding_difference"),
    ("percent_scale", "percentage_scale"),
    ("period", "period_mismatch"),
    ("column", "reference_column"),
    ("uncited", "uncited_derived_statistic:ambiguous_cell"),
])
async def test_report_number_failure_reasons_are_distinct_and_do_not_admit_wrong_values(tmp_path, case, expected):
    source = tmp_path / "measurements.csv"
    source.write_bytes(b"raw,share\n12.345,0.25\n")
    sql = "SELECT '2025-03' as period, raw, share, ROUND(raw, 1) AS rounded FROM measurements"

    def report(ctx):
        ref, = query_refs(ctx)
        line = {
            "exact": annotated("12.345", outlet("metric", ref, "raw", 0, "2025-03")),
            "explicit_rounded_cell": annotated("12.3", outlet("metric", ref, "rounded", 0, "2025-03")),
            "rounding": annotated("12.3", outlet("metric", ref, "raw", 0, "2025-03")),
            "percent_scale": annotated("25%", outlet("metric", ref, "share", 0, "2025-03")),
            "period": "2025-04 " + annotated("12.345", outlet("metric", ref, "raw", 0, "2025-03")),
            "column": annotated("12.345", outlet("metric", ref, "missing", 0, "2025-03")),
            "uncited": "Average: 30",
        }[case]
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown",
                                              "content": f"## Question\nReview the measure.\n## Answer\n{line}\n## Evidence\n{ref}"}))

    task, verdict, _ = await run_analysis(tmp_path, source, [
        connect(measurements=source), tool_step(("data.query", {"sql": sql})), report,
        lambda ctx: result_step("Reviewed.", {"analysis": written_artifact(ctx)}, query_refs(ctx)),
    ], goal="Review the measure.", required=["analysis"], model_calls=4)
    check = next(item for item in verdict.checks if item.id == "report_numbers")
    assert task.status is (TaskStatus.FAILED if expected else TaskStatus.SUCCEEDED)
    if expected:
        assert f"[{expected}]" in check.detail
