"""A proved fanout is visible only when a delivered report uses that query."""
from decimal import Decimal

import pytest

from harness.personal.analysis_types import BaselineBody
from harness.personal.recompute import frozen_sources
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.tools.connectors import data, data_sql
from harness.tools.connectors.data import query_readonly

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_w5_da1_analysis import annotated, outlet, published_archive, query_rows
from .test_w6_s4b_memory import result, write


pytestmark = pytest.mark.asyncio
PERIOD = "2031-04"
ORDERS = b"order_id,period,gross\nP101,2031-04,88.25\nP102,2031-04,127.40\nP103,2031-04,36.10\nP104,2031-04,20.00\n"
CHECKS = b"order_id,disposition,check_units\nP101,signed,2\nP101,signed,3\nP102,signed,7\nP103,packed,99\n"
SELECT = f"SELECT '{PERIOD}' AS period, sum(o.gross::DECIMAL(12,2)) AS gross FROM orders o "
JOIN = (SELECT + "JOIN delivery_checks c ON c.order_id=o.order_id "
        f"WHERE o.period='{PERIOD}' AND c.disposition='signed'")
MIXED = JOIN.replace(" AS gross FROM ", " AS gross, SUM(c.check_units) AS units FROM ")
CORRECTED = (SELECT + f"WHERE o.period='{PERIOD}' AND EXISTS (SELECT 1 FROM delivery_checks c "
             "WHERE c.order_id=o.order_id AND c.disposition='signed')")
KEY_CHECK = ("SELECT order_id, count(*) AS matches FROM delivery_checks WHERE disposition='signed' "
             "GROUP BY order_id ORDER BY order_id")


def query(sql):
    return tool_step(("data.query", {"sql": sql}))


def answer(expected, column):
    def write_answer(ctx):
        ref = query_refs(ctx)[-1]
        rows = query_rows(ctx, ref)
        assert rows == ([[PERIOD, "303.90", expected]] if column == "units" else [[PERIOD, expected]])
        measure = annotated(expected, outlet(column, ref, column, 0, PERIOD))
        return write("合计 " + measure + (" 件" if column == "units" else " 元"))

    return write_answer


def investigate(ctx):
    seen = "\n".join(tool_texts(ctx))
    assert 'orders."gross" repeats from delivery_checks on 1 matched key(s)' in seen
    assert "up to 2 matches per key" in seen and "consider EXISTS" in seen
    ref = query_refs(ctx)[-1]
    assert query_rows(ctx, ref) == [[PERIOD, "303.90"]]
    return query(KEY_CHECK)


def correct_after_key_check(ctx):
    assert query_rows(ctx, query_refs(ctx)[-1]) == [["P101", "2"], ["P102", "1"]]
    return query(CORRECTED)


@pytest.mark.parametrize("memory_lookup", [False, True], ids=["desktop-verifier", "web-memory-verifier"])
async def test_grain_warning_and_correction_from_the_original_project(repos, tmp_path, memory_lookup):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, enabled=memory_lookup, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, peer, _):
        project = (await response_json(api.post("/projects", json={"name": "合成签收核算"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        published = {}
        for alias, content in (("orders", ORDERS), ("delivery_checks", CHECKS)):
            published[alias] = await response_json(api.post(f"/foreground/projects/{project}/uploads",
                params={"filename": f"{alias}.csv"}, headers={"Idempotency-Key": alias}, content=content))
        current = (await response_json(api.get(f"/projects/{project}/sources")))["items"]
        paths = {source["id"]: source["path"] for source in current}
        sources = [row["source_id"] for row in published.values()]

        async def run(key, *, corrected=False, safe_projection=False):
            connects = [tool_step(("data.connect", {"path": paths[row["source_id"]], "name": alias}))
                        for alias, row in published.items()]
            follow_up = [investigate, correct_after_key_check] if corrected else []
            total = "12" if safe_projection else "215.65" if corrected else "303.90"
            column = "units" if safe_projection else "gross"
            suspect_delivery = not (corrected or safe_projection)
            model._script.extend([*connects, query(MIXED if safe_projection else JOIN), *follow_up, answer(total, column),
                                  lambda ctx: result(ctx, "recompute" if memory_lookup else None)])
            question = ("四月有签收记录的明细合计多少件？正文仅报告件数。"
                        if safe_projection else "四月有签收记录的订单，每单只计一次。合计多少？")
            admitted = await response_json(send(api, cid, question, key,
                                                mode="analysis", source_ids=sources))
            finished = await system.worker().run_once()
            assert finished.task_id == admitted["task_id"] and finished.status == "succeeded", finished.error
            verdict = (await repos.verifications.list_for_task(finished.task_id))[-1]
            assert verdict.status == "passed"
            assert any(check.id == "report_numbers" and check.status == "passed" for check in verdict.checks)
            reviews = [check for check in verdict.checks if check.id == "join_grain_review"]
            assert bool(reviews) is suspect_delivery
            timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
            reply = next(item for item in timeline["items"] if item["id"] == admitted["reply_id"])
            assert f"合计 {total}" in reply["text"]
            assert ("口径待核" in reply["text"]) is suspect_delivery
            assert "汇总口径未核实" not in reply["text"]
            full = await api.get(reply["full_text_url"])
            assert full.status_code == 200 and full.text == reply["text"]
            assert (await peer.get(reply["full_text_url"])).status_code == 404

            # Artifact lineage is unchanged, including the interim unsafe query
            # in the corrected arm. The current answer actually cites another ref.
            _, archive = await published_archive(api, finished.task_id)
            assert (len(archive["queries"]) > 1) is corrected
            original, *rest = archive["queries"]
            query_ref = original["query_ref"]
            original_proof = await response_json(api.get(f"/artifacts/{query_ref}"))
            assert original_proof["join_grain"]["findings"][0]["max_matches"] == 2
            assert original_proof["join_grain"]["findings"][0]["output_columns"] == ["gross"]
            if reviews:
                assert reviews[0].evidence_refs == [query_ref]
            if corrected:
                proof = await response_json(api.get(f"/artifacts/{rest[-1]['query_ref']}"))
                assert "join_grain" not in proof

            version_state = await repos.subscriptions.current_versions(ACTOR.scope_id, list(paths.values()))
            snapshot = {"source_versions": {logical: {"path": event.payload["version_path"], "sha256": event.payload["sha256"]}
                                             for logical, event in version_state.items()}}
            frozen, digests = frozen_sources(BaselineBody.model_validate(archive), snapshot)
            replay = await query_readonly(frozen, [archive["queries"][-1]["sql"]], rows=1, digests=digests)
            output_index = replay[0]["columns"].index(column)
            assert len(replay[0]["rows"]) == 1 and Decimal(str(replay[0]["rows"][0][output_index])) == Decimal(total)
            assert "join_grain" not in replay[0]

        await run("unresolved")
        await run("corrected", corrected=True)
        await run("same-receipt-safe-column", safe_projection=True)


async def test_expired_grain_review_follows_the_delivered_column_only(repos, tmp_path, monkeypatch):
    """Keep the real query, receipt and verifier. Control elapsed time in the SQL executor."""
    original = data._sql_process

    async def expire_join(request, authority=None):
        if not any("JOIN" in sql for sql in request.get("statements", [])):
            return await original(request, authority)
        with monkeypatch.context() as patches:
            ticks = iter([0.0, 2.01])
            patches.setattr(data_sql, "monotonic", lambda: next(ticks))
            return data_sql.execute(request)

    monkeypatch.setattr(data, "_sql_process", expire_join)
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, peer, _):
        project = (await response_json(api.post("/projects", json={"name": "口径核对"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        connects, sources = [], []
        for alias, content in (("orders", ORDERS), ("delivery_checks", CHECKS)):
            upload = await response_json(api.post(f"/foreground/projects/{project}/uploads",
                params={"filename": f"{alias}.csv"}, headers={"Idempotency-Key": alias}, content=content))
            sources.append(upload["source_id"])
            items = (await response_json(api.get(f"/projects/{project}/sources")))["items"]
            path = next(item["path"] for item in items if item["id"] == sources[-1])
            connects.append(tool_step(("data.connect", {"path": path, "name": alias})))

        sql = MIXED.replace("SUM(c.check_units)", "MAX(c.check_units)")
        for key, column, value in (("late", "gross", "303.90"), ("maximum", "units", "7"),
                                   ("corrected", "gross", "215.65")):
            def cite(ctx):
                assert "unknown (time_budget)" in "\n".join(tool_texts(ctx))
                ref = query_refs(ctx)[-1]
                assert query_rows(ctx, ref)[0][1 if column == "gross" else 2] == value
                return write("合计 " + annotated(value, outlet(column, ref, column, 0, PERIOD)))

            follow = [query(CORRECTED)] if key == "corrected" else []
            model._script.extend([*connects, query(sql), *follow, cite, lambda ctx: result(ctx, "recompute")])
            turn = await response_json(send(api, cid, "核对汇总", key, mode="analysis", source_ids=sources))
            task = await system.worker().run_once()
            assert task.task_id == turn["task_id"] and task.status == "succeeded", task.error
            verdict = (await repos.verifications.list_for_task(task.task_id))[-1]
            assert verdict.status == "passed"
            assert not any(c.id == "join_grain_review" for c in verdict.checks)
            notices = [c for c in verdict.checks if c.id == "join_grain_unverified_notice"]
            assert bool(notices) == (key == "late")
            if notices:
                ref, = notices[0].evidence_refs
                record = await response_json(api.get(f"/artifacts/{ref}"))
                assert record["join_grain"] == {"status": "unknown", "reason": "time_budget",
                                                "unchecked_columns": ["gross"]}
            timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
            reply = next(item for item in timeline["items"] if item["id"] == turn["reply_id"])
            assert f"合计 {value}" in reply["text"] and "口径待核" not in reply["text"]
            assert ("汇总口径未核实" in reply["text"]) == (key == "late")
            assert (await api.get(reply["full_text_url"])).text == reply["text"]
            assert (await peer.get(reply["full_text_url"])).status_code == 404
