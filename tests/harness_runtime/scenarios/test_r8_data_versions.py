import pytest

from tests.environments.benchmarks.test_r8_data_quality import GOAL, NORTH, SOUTH, STACK
from harness.contracts import RunLane, TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system, query_rows


def connect(**paths):
    return tool_step(*[("data.connect", {"path": str(path), "name": alias}) for alias, path in paths.items()])


def query(sql):
    return tool_step(("data.query", {"sql": sql}))


def write_analysis(ctx):
    ref = query_refs(ctx)[-1]
    text = f"## Question\nValidate the data.\n## Answer\nThe query evidence is attached.\n## Evidence\n{ref}"
    return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": text}))


def submit(ctx):
    return result_step("Analysis ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx)[-1:])


async def execute(api, system, source_paths, key, *, goal="Validate the declared data sources."):
    response = await api.post("/tasks", headers={"Idempotency-Key": key}, json={
        "goal": goal, "capability_ref": "data_analysis@4", "prefer_background": True,
        "input_refs": [f"file:{path}" for path in source_paths], "limits": {"max_model_calls": 8},
        "acceptance": {"required_artifacts": ["analysis"], "checks": [
            {"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"},
        ]},
    })
    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
    return await system.tasks.get(ACTOR.scope_id, task_id)


@pytest.mark.asyncio
async def test_r8_daily_entry_verifies_the_same_explicit_stack(tmp_path):
    north, south = tmp_path / "north.csv", tmp_path / "south.csv"
    north.write_bytes(NORTH)
    south.write_bytes(SOUTH)
    model = ScriptedModelAdapter([connect(north=north, south=south), query(STACK), write_analysis, submit])
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        task = await execute(api, system, [north, south], "daily-stack", goal=GOAL)
        assert task.status is TaskStatus.SUCCEEDED, task.error
        query_ref, = query_refs(model.calls[-1])
        receipt = (await api.get(f"/artifacts/{query_ref}")).raise_for_status().json()
        body = (await api.get(f"/artifacts/{receipt['csv_ref']}")).raise_for_status().content
    assert receipt["stack_review"]["source_rows"] == {"north": 4, "south": 2}
    assert body.count(b"north,Oak,open,2.000,True\n") == 2
    assert b"north,Larch,closed,,False\n" in body and b"north,Ash,open,0.000,True\n" in body
    assert {"name": "quantity", "null": 2, "blank": 0, "zero": 1} in receipt["data_quality"]["columns"]


@pytest.mark.asyncio
async def test_r8_daily_join_reports_coverage_and_marks_complex_unknown(tmp_path):
    transactions = tmp_path / "transactions.csv"
    transactions.write_bytes(b"id,label,amount\nA,Same Name,10\nB,Same Name,5\n,Unassigned,7\n")
    checks = tmp_path / "checks.csv"
    checks.write_bytes(b"id,outcome\nA,pass\nA,review\nC,pass\n")
    refs = []

    def next_query(ctx):
        refs.extend(query_refs(ctx))
        report = "\n".join(tool_texts(ctx))
        assert "transactions unmatched=2/3, missing key=1" in report
        assert "checks unmatched=1/3, missing key=0, repeated keys=1" in report
        assert "possible repeated sum input" in report
        return query("WITH c AS (SELECT DISTINCT id FROM checks) SELECT SUM(t.amount) FROM transactions t JOIN c USING(id)")

    def finish(ctx):
        refs.append(query_refs(ctx)[-1])
        assert "JOIN grain review: unknown (query_shape)" in "\n".join(tool_texts(ctx))
        assert query_rows(ctx, refs[-1]) == [["10"]]
        return write_analysis(ctx)

    model = ScriptedModelAdapter([connect(transactions=transactions, checks=checks), query(
        "SELECT SUM(t.amount) AS amount FROM transactions t LEFT JOIN checks c USING(id)"), next_query, finish, submit])
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        task = await execute(api, system, [transactions, checks], "join-coverage")
        assert task.status is TaskStatus.SUCCEEDED, task.error
        receipts = [(await api.get(f"/artifacts/{ref}")).raise_for_status().json() for ref in refs]
    assert receipts[0]["join_coverage"]["sides"][0]["key"] == "id"
    assert receipts[1]["join_grain"]["status"] == "unknown" and "join_coverage" not in receipts[1]


@pytest.mark.asyncio
async def test_r8_two_input_analysis_stops_on_file_change_and_requeries_new_version(tmp_path):
    north, south = tmp_path / "north.csv", tmp_path / "south.csv"
    north.write_bytes(b"units\n2\n")
    south.write_bytes(b"units\n3\n")
    sql = "SELECT SUM(units) AS total FROM (SELECT units FROM north UNION ALL SELECT units FROM south)"
    old_refs = []

    def save_original(ctx):
        old_refs.extend(query_refs(ctx))
        assert query_rows(ctx, old_refs[-1]) == [["5"]]
        return write_analysis(ctx)

    def change_after_connect(ctx):
        south.write_bytes(b"units\n8\n")
        return query(sql)

    def stopped(ctx):
        assert not query_refs(ctx)
        assert any("source changed" in text or "different revision" in text for text in tool_texts(ctx))
        return result_step("An input changed; the previous query cannot verify the new inputs.")

    def save_new(ctx):
        assert query_rows(ctx, query_refs(ctx)[-1]) == [["10"]]
        return write_analysis(ctx)

    model = ScriptedModelAdapter()
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        model._script = [connect(north=north, south=south), query(sql), save_original, submit]
        original = await execute(api, system, [north, south], "original-versions")
        assert original.status is TaskStatus.SUCCEEDED, original.error
        model._script.extend([connect(north=north, south=south), change_after_connect, stopped,
                              lambda _: result_step("Stopped at source version change.")])
        changed = await execute(api, system, [north, south], "changed-version")
        assert changed.status is TaskStatus.FAILED and not changed.result_ref
        model._script = model._script[:len(model.calls)]
        model._script.extend([connect(north=north, south=south), query(sql), save_new, submit])
        fresh = await execute(api, system, [north, south], "fresh-versions")
        assert fresh.status is TaskStatus.SUCCEEDED, fresh.error
        old = (await api.get(f"/artifacts/{old_refs[-1]}")).raise_for_status().json()
        new_ref = query_refs(model.calls[-1])[-1]
        new = (await api.get(f"/artifacts/{new_ref}")).raise_for_status().json()
    assert list(old["source_versions"].values()) != list(new["source_versions"].values())
