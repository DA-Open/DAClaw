"""Main archives fitted output for history. Watch can only replay verified SQL."""
import json

import pytest

from harness.contracts import Subscription
from harness.personal.decision import read_recompute
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import Clock
from ..watch_kit import WatchCase
from .test_analysis_delivery import draft
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_delivery_feedback import api_client
from .test_personal_window import T0
from .test_w4_http_ops import response_json
from .test_w5_da1_analysis import annotated, outlet
from .test_w6_s4b_memory import archive_record, post, result, setup, write


@pytest.mark.asyncio
async def test_ambiguous_business_totals_excluded_from_watch(tmp_path):
    path = tmp_path / "sales.csv"
    path.write_text("claim_id,amount\nA,12\nA,12\nB,12\n", encoding="utf-8")
    model = ScriptedModelAdapter([
        tool_step(("data.connect", {"path": str(path), "name": "sales"})),
        tool_step(("data.query", {"sql": "SELECT 'all' AS period, SUM(amount) AS gross, "
                                 "SUM(DISTINCT amount) AS per_amount, count(*) AS rows_seen FROM sales"})),
        lambda ctx: write("Rows " + annotated("3", outlet("n", query_refs(ctx)[0], "rows_seen", 0, "all"))),
        lambda ctx: result(ctx, "recompute"),
    ])
    system = setup(tmp_path, InMemoryRepositories(), model)
    async with system.lifespan(), api_client(system) as api:
        task = await post(api, path, "source-quality", "Count records.")
        done = await system.worker().run_once()
        assert done.status == "succeeded", done.error
        ref, archive = await archive_record(api, task["task_id"])
        assert archive["queries"][0]["columns"] == ["period", "gross", "per_amount", "rows_seen"]
        candidate, = await response_json(api.get("/subscriptions/watch-candidates", params={"baseline_ref": ref}))
        assert candidate["numeric_columns"] == ["rows_seen"]
        for name in ("gross", "per_amount"):
            sub = Subscription(scope_id="s1", owner_id="u1", goal="监控", subject_ref=str(path),
                               resources=[str(path)], event_filter={"kind": "source_changed"},
                               capability_ref="analysis_watch@1", baseline_ref=ref,
                               watch=dict(query_index=0, column=name, min_relative_change=0.1))
            with pytest.raises(ValueError, match="numeric column"):
                await system.proactive.create_subscription(sub)


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed,bind", [(False, False), (True, False), (True, True)],
                         ids=["science-only", "mixed", "from-outputs"])
async def test_verified_science_history_and_watch_projection(tmp_path, mixed, bind):
    pytest.importorskip("sklearn")
    repos, clock = InMemoryRepositories(), Clock(T0)
    case = WatchCase(tmp_path, repos, clock, data_version_root=tmp_path / "versions")
    system = case.system = setup(tmp_path, repos, case.model, clock=clock)
    path = tmp_path / "points.csv"
    path.write_text("id,x,y,part\nA,1,1,train\nB,2,3,train\nC,3,5,train\nD,4,7,train\n"
                    "E,5,9,train\nF,6,11,train\nP,7,,predict\n", encoding="utf-8")
    sql = "SELECT 'all' AS period, avg(y) AS mean_y FROM points"
    science = {"sql": "SELECT *, '2027-03' AS period FROM points",
               "science": {"method": "linear_regression", "key": "id", "features": ["x"], "target": "y",
                           "split": "part", "keep": ["id", "period"], "output": "estimate"}}

    def answer(ctx):
        fit, *other = query_refs(ctx)
        text = "2027-03 prediction for P {{pred}}."
        refs = [outlet("pred", fit, "estimate", 0, "2027-03")]
        if mixed:
            text += "\nOverall {{overall}}."
            refs.append(outlet("overall", other[0], "mean_y", 0, "all"))
        return tool_step(draft(text, fit, number_refs=refs))

    async with system.lifespan(), api_client(system) as api:
        case.steps.extend([tool_step(("data.connect", {"path": str(path), "name": "points"})),
                           tool_step(("data.query", science))])
        if mixed:
            case.steps.append(tool_step(("data.query", {"sql": sql})))
        if bind:
            case.steps.append(tool_step(("data.query", {"sql": "SELECT count(*) AS scratch FROM points"})))
        selected = ["@outputs"] if bind else None
        case.steps.extend([answer, lambda ctx: result(ctx, "recompute", evidence=selected)])
        task = await post(api, path, "analysis", "Predict y for P.")
        done = await system.worker().run_once()
        assert done.status == "succeeded", done.error
        ref, archive = await archive_record(api, task["task_id"])
        output, = archive["science_outputs"]
        assert output["method"] == "linear_regression" and "sql" not in output
        assert output["source_versions"] == [archive["sources"][0]["sha256"]]
        estimate = output["values"][0][output["columns"].index("estimate")]
        assert float(estimate) == pytest.approx(13)
        assert [query["sql"] for query in archive["queries"]] == ([sql] if mixed else [])

        def historical(ctx):
            read = json.loads(tool_texts(ctx)[-1].splitlines()[1])
            version = output["source_versions"][0][:12]
            assert read["query_source_versions"] == {output["query_ref"]: [version]}
            citation = dict(memory_ref=ref, query_ref=output["query_ref"], column="estimate", row=0, period="2027-03")
            return write(f"当时归档于 {archive['archived_at'][:10]}（数据版本 {version}），"
                         f"2027-03 P 的预测值为 {estimate}<!-- da-history: {json.dumps(citation)} -->。")

        case.steps.extend([tool_step(("memory.read", {"ref": ref, "query_ref": output["query_ref"]})),
                           historical, lambda ctx: result(ctx, "historical", [ref])])
        await post(api, None, "history", "只看上次报告，不要给我现在的数")
        previous = await system.worker().run_once()
        assert previous.status == "succeeded", previous.error

        options = await response_json(api.get("/subscriptions/watch-candidates", params={"baseline_ref": ref}))
        assert [o["numeric_columns"] for o in options] == ([["mean_y"]] if mixed else [])
        sub = Subscription(scope_id="s1", owner_id="u1", goal="追踪均值", subject_ref=str(path),
                           resources=[str(path)], event_filter={"kind": "source_changed"},
                           capability_ref="analysis_watch@1", baseline_ref=ref,
                           watch=dict(query_index=0, column="estimate", min_relative_change=0.2))
        with pytest.raises(ValueError):
            await system.proactive.create_subscription(sub)
        if mixed:
            sub.watch["column"] = "mean_y"
            sub = await system.proactive.create_subscription(sub)
            await response_json(api.put("/datasets/versions", params={"source_path": str(path)},
                                        headers={"Idempotency-Key": "new"},
                                        content=b"x,y\n" + b"1,12\n" * 6))
            await case.admitted(sub, path)

            def check_scope(decision, obs):
                assert output["query_ref"] not in json.dumps(obs["baseline"])
                assert len(obs["recompute"]["queries"]) == 1

            watch = await case.run(edit=check_scope)
            assert watch.status == "succeeded", watch.error
            checked = await read_recompute(repos, system.artifacts, watch)
            assert (checked.threshold.old, checked.threshold.new) == (6, 12)
            assert (await case.checks())["recompute_replay"].status == "passed"

        system.policy.users["s1"].pop("main")
        assert (await api.get("/subscriptions/watch-candidates", params={"baseline_ref": ref})).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong_metric", [False, True])
async def test_long_archive_checks_exact_cell_beyond_memory_preview(tmp_path, wrong_metric):
    from harness.personal.analysis_types import ANSWER_CHARS
    from .test_w5_da1_analysis import snapshots
    from .test_w6_s4b_memory import HISTORY_GOAL, archive_steps, history_line

    path = tmp_path / "ledger.csv"
    path.write_text("month,gross,refund\n", encoding="utf-8")
    script = ScriptedModelAdapter()
    system = setup(tmp_path, InMemoryRepositories(), script)

    def long_answer(ctx):
        ref = query_refs(ctx)[-1]
        return write("Summary. " * 240 +
                     f"2027-03 净销售额 {annotated('2307.39', outlet('mar', ref, 'net', 1, '2027-03'))}。")

    async with system.lifespan(), api_client(system) as api:
        first, _ = await snapshots(api, path)
        steps = archive_steps(first["version_path"], second_metric=True)
        steps[2] = long_answer
        script._script.extend(steps)
        task = await post(api, first["version_path"], "archive", "统计 2027-03 净销售额", version=4)
        assert (await system.worker().run_once()).status == "succeeded"
        ref, body = await archive_record(api, task["task_id"])
        assert len(body["answer"]) == ANSWER_CHARS and "da-ref" not in body["answer"]
        script._script.extend([tool_step(("memory.read", {"ref": ref})),
                               write(history_line(ref, body, wrong_metric=wrong_metric)),
                               lambda ctx: result(ctx, "historical", [ref])])
        queued = await post(api, first["version_path"], "history", HISTORY_GOAL)
        await system.worker().run_once()
        done = await system.tasks.get("s1", queued["task_id"])
        if wrong_metric:
            assert done.status == "failed" and "archived answer's cited cell" in done.error.message
        else:
            assert done.status == "succeeded", done.error
