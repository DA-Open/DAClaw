"""Check V5 Markdown and brief references with independent warehouse figures."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio

from harness.contracts import CandidateResult, ExecutionContext, TaskStatus, ToolCall, new_id
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs, written_artifact
from .test_delivery_feedback import api_client
from .test_w4_http_ops import response_json
from .test_w5_da1_analysis import LIMITS, annotated, outlet
from .test_w6_s4b_memory import V4, V5, archive_record, post, setup, write

pytestmark = pytest.mark.asyncio

PERIOD = "2029-11"
OTHER = "2029-10"
DATA = {
    1: b"period,gross,credits,stock\n2029-10,913.24,20.02,19\n2029-11,1673.28,25.07,22\n",
    2: b"period,gross,credits,stock\n2029-10,941.86,20.02,21\n2029-11,1992.43,74.12,25\n",
}
OLD = "1648.21"
CURRENT = "1918.31"
SQL = "SELECT period, gross::DECIMAL(12,2)-credits::DECIMAL(12,2) AS subtotal, stock FROM shipments"
ARCHIVE_DAY = datetime(2030, 1, 6, 18, tzinfo=timezone.utc)


async def upload(api, path, version):
    return await response_json(api.put(
        "/datasets/versions", params={"source_path": str(path)},
        headers={"Idempotency-Key": f"{path.stem}-v{version}"}, content=DATA[version],
    ))


async def invoke(case, tool, args):
    result = await case.system.gateway.invoke(case.execution, ToolCall(
        tool=tool, args=args, logical_key=new_id("draft"),
    ))
    return result


async def claim(system, api, latest, *, compare=False, version=5, extra_inputs=()):
    goal = "上次报告与当前数据的仓储小计分别是多少？" if compare else "重算当前仓储小计。"
    queued = await response_json(api.post("/tasks", headers={"Idempotency-Key": "draft"}, json={
        "goal": goal, "capability_ref": f"data_analysis@{version}",
        "input_refs": [f"file:{latest['version_path']}", *extra_inputs],
        "limits": LIMITS.model_dump(mode="json"),
        "acceptance": {"required_artifacts": ["analysis"],
                       "checks": [{"id": name} for name in (V5 if version == 5 else V4)]},
    }))
    lease = await system.tasks.claim("warehouse", [queued["run_lane"]])
    task = await system.tasks.get(ACTOR.scope_id, queued["task_id"])
    return SimpleNamespace(system=system, task=task, latest=latest, execution=ExecutionContext(
        lease=lease, actor=ACTOR, agent_role=task.agent_role, run_lane=task.run_lane,
    ))


async def query(case, sql):
    connected = await invoke(case, "data.connect", {"name": "shipments", "path": case.latest["version_path"]})
    assert connected.status == "succeeded", connected.summary
    measured = await invoke(case, "data.query", {"sql": sql})
    assert measured.status == "succeeded", measured.summary
    case.query_ref = re.search(r"(?m)^query_ref: (\S+)", measured.summary)[1]


async def verify_markdown(case, body, *, compare=False, report=None, version=5):
    content = f"## Question\nWarehouse subtotal\n\n## Answer\n{body}\n\n## Evidence\nVersioned queries"
    wrote = await invoke(case, "artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": content})
    assert wrote.status == "succeeded", wrote.summary
    candidate = CandidateResult(summary="Warehouse review complete.", artifact_refs={"analysis": wrote.artifact_refs[0]},
                                evidence_refs=[case.query_ref])
    if version == 5:
        candidate.time_intent = "compare" if compare else "recompute"
        candidate.memory_refs = [case.memory_ref] if compare else []
    if report:
        candidate.artifact_refs["report"] = report
    verdict = await case.system.verifier.verify(candidate, case.task)
    return next(check for check in verdict.checks if check.id == "report_numbers")


async def render_brief(case, body, refs=()):
    return await invoke(case, "reports.render", {"title": "Warehouse brief", "sections": [
        {"type": "narrative", "text": body, "number_refs": list(refs)},
    ]})


def historic(case, value=OLD, **overrides):
    fields = {"memory_ref": case.memory_ref, "query_ref": case.archive["queries"][0]["query_ref"],
              "column": "subtotal", "row": 1, "period": PERIOD}
    return f"{value}<!-- da-history: {json.dumps(fields | overrides)} -->"


@pytest_asyncio.fixture
async def comparison(repos, tmp_path):
    path = tmp_path / "warehouse.csv"
    path.touch()
    script = ScriptedModelAdapter()
    system = setup(tmp_path, repos, script, clock=Clock(ARCHIVE_DAY))
    async with system.lifespan(), api_client(system) as api:
        before = await upload(api, path, 1)
        script._script.extend([
            tool_step(("data.connect", {"name": "shipments", "path": before["version_path"]})),
            tool_step(("data.query", {"sql": SQL + " ORDER BY period"})),
            lambda ctx: write(f"{PERIOD} subtotal {annotated(OLD, outlet('old', query_refs(ctx)[0], 'subtotal', 1, PERIOD))}."),
            lambda ctx: result_step("Warehouse archive.", {"analysis": written_artifact(ctx)}, query_refs(ctx)),
        ])
        seed = await post(api, before["version_path"], "archive", "归档仓储小计", version=4)
        completed = await system.worker().run_once()
        assert completed.status is TaskStatus.SUCCEEDED, completed.error
        memory_ref, archive = await archive_record(api, seed["task_id"])
        case = await claim(system, api, await upload(api, path, 2), compare=True)
        case.memory_ref, case.archive = memory_ref, archive
        receipt = await invoke(case, "memory.read", {"ref": memory_ref})
        assert receipt.status == "succeeded", receipt.summary
        await query(case, SQL + " ORDER BY period")
        yield case


def comparison_rows(case, *, header=PERIOD, row_period="", old_value=OLD, current_value=CURRENT, use_ref=True,
                    current_sha=None, old_ref=None, current_ref=None, brief=False, layout="outer"):
    archive_hash = case.archive["sources"][0]["sha256"][:12]
    old_ref = old_ref or historic(case, old_value)
    ref = current_ref or outlet("reading", case.query_ref, "subtotal", 1, PERIOD)
    rendered = "{{reading}}" if brief else annotated(current_value, ref)
    current_text = rendered if use_ref else current_value
    current_source = f"（数据版本 {current_sha}）" if current_sha is not None else "本轮资料"
    old_label = f"Previous archived（归档于 {ARCHIVE_DAY.date()}）"
    old_source = f"（数据版本 {archive_hash}）"
    if layout == "mixed-two":
        rows = [
            f"| Version | {header} subtotal |",
            ":-: | -:",
            f"{old_label}{old_source} | {row_period} {old_ref}",
            f"Current {current_source} | {row_period} {current_text}",
        ]
    else:
        rows = [
            f"| Version | {header} subtotal | Provenance |",
            "|---|---:|---|",
            f"| {old_label} | {row_period} {old_ref} | {old_source} |",
            f"| Current | {row_period} {current_text} | {current_source} |",
        ]
        if layout == "bare":
            rows = [row.strip("| ") for row in rows]
    return "\n".join(rows), [ref] if brief and use_ref else []


async def test_v5_recompute_keeps_comment_wire_and_unique_fallback(repos, tmp_path):
    path = tmp_path / "warehouse.csv"
    path.touch()
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), api_client(system) as api:
        case = await claim(system, api, await upload(api, path, 2))
        await query(case, f"SELECT period, gross::DECIMAL(12,2)-credits::DECIMAL(12,2) AS subtotal "
                          f"FROM shipments WHERE period = '{PERIOD}'")
        reference = outlet("verified", case.query_ref, "subtotal", 0, PERIOD)
        valid = annotated(CURRENT, reference)
        alternatives = {
            "missing-colon": valid.replace("da-ref:", "da-ref"),
            "outside-bold": valid.replace(CURRENT, f"**{CURRENT}**"),
            "inside-bold": f"**{valid}**",
            "uncited-unique": CURRENT,
        }
        results = {key: await verify_markdown(case, f"当前小计 {line}。") for key, line in alternatives.items()}
        observed = {key: row.status for key, row in results.items()}
        assert observed == {"missing-colon": "failed", "outside-bold": "failed",
                            "inside-bold": "passed", "uncited-unique": "passed"}, observed
        assert all("da-ref:" in results[key].detail and "immediately after" in results[key].detail
                   for key in ("missing-colon", "outside-bold"))


@pytest.mark.parametrize("brief", [False, True], ids=["markdown", "brief"])
async def test_v5_table_period_and_current_version_sources(comparison, brief):
    case = comparison
    old_sha = case.archive["sources"][0]["sha256"]
    new_sha = case.latest["sha256"]
    controls = {
        "column-header": ({}, True),
        "bare-three-columns": ({"layout": "bare", "current_sha": new_sha}, True),
        "mixed-two-columns": ({"layout": "mixed-two", "current_sha": new_sha}, True),
        "current-sha": ({"row_period": PERIOD, "current_sha": new_sha}, True),
        "header-and-current-sha": ({"current_sha": new_sha}, True),
        "ambiguous-header": ({"header": f"{PERIOD} / {OTHER}"}, False),
        "row-header-conflict": ({"header": OTHER, "row_period": PERIOD}, False),
        "archive-wrong-value": ({"old_value": CURRENT, "row_period": PERIOD}, False),
        "malformed-history": ({"old_ref": historic(case).replace("da-history:", "da-history"), "row_period": PERIOD}, False),
        "archive-bad-row": ({"old_ref": historic(case, row=4), "row_period": PERIOD}, False),
        "archive-bad-column": ({"old_ref": historic(case, column="stock"), "row_period": PERIOD}, False),
        "foreign-current-receipt": ({"current_ref": outlet("reading", case.archive["queries"][0]["query_ref"],
                                                         "subtotal", 1, PERIOD), "row_period": PERIOD}, False),
        "current-bad-row": ({"current_ref": outlet("reading", case.query_ref, "subtotal", 4, PERIOD),
                             "row_period": PERIOD}, False),
        "current-bad-column": ({"current_ref": outlet("reading", case.query_ref, "missing", 1, PERIOD),
                                "row_period": PERIOD}, False),
        "wrong-current-sha": ({"current_sha": old_sha, "row_period": PERIOD}, False),
        "undisambiguated-current": ({"use_ref": False}, False),
    }
    if not brief:
        controls["current-wrong-value"] = ({"current_value": OLD, "row_period": PERIOD}, False)

    rendered = {}
    results = {}
    for name, (opts, _) in controls.items():
        text, refs = comparison_rows(case, brief=brief, **opts)
        if brief:
            result = await render_brief(case, text, refs)
            check = result.status == "succeeded"
            rendered[name] = result
            results[name] = check, result.error.message if result.error else result.summary
        else:
            result = await verify_markdown(case, text, compare=True)
            results[name] = result.status == "passed", result.detail

    failures = {name: detail for name, (ok, detail) in results.items() if ok != controls[name][1]}
    assert not failures, failures
    assert "period" in results["ambiguous-header"][1]
    assert "period" in results["row-header-conflict"][1]
    assert "data version" in results["wrong-current-sha"][1]
    assert "da-history:" in results["malformed-history"][1]
    if brief:
        report_id = rendered["header-and-current-sha"].artifact_refs[0]
        html = (await case.system.artifacts.read(report_id, ACTOR)).content.decode()
        assert new_sha in html and "da-history" not in html
        text, _ = comparison_rows(case, current_sha=new_sha)
        assert (await verify_markdown(case, text, compare=True, report=report_id)).status == "passed"


@pytest.mark.parametrize("brief", [False, True], ids=["markdown", "brief"])
async def test_v5_does_not_inherit_from_false_or_unrelated_tables(comparison, brief):
    case = comparison
    text, refs = comparison_rows(case, brief=brief)
    header, divider, old_line, latest = text.splitlines()
    cases = [
        "\n".join([header, "| alignment | is | absent |", old_line, latest]),
        f"{header}\n{divider}\n| description | none | none |\n\n{old_line}\n{latest}",
        f"{header}\n{divider}\n| description | none | none |\n\n"
        f"| Provenance | subtotal | Source |\n{divider}\n{old_line}\n{latest}",
        "\x60\x60\x60markdown\n" + text + "\n\x60\x60\x60",
        f"<!--\n{header}\n{divider}\n-->\n{old_line}\n{latest}",
        f"<pre>\n{header}\n{divider}\n{old_line}\n{latest}\n</pre>",
        f"{header}\n{divider}\n> {old_line}\n> {latest}",
        f"{header}\n{divider}\n{old_line} extra |\n{latest}",
        "\n".join([header.replace(f"Version | {PERIOD}", f"Version {PERIOD} |"), divider, old_line, latest]),
    ]
    for sample in cases:
        if brief:
            answer = await render_brief(case, sample, refs)
            assert answer.status == "failed", sample
        else:
            answer = await verify_markdown(case, sample, compare=True)
            assert answer.status == "failed", sample



async def test_v5_current_version_matches_each_cited_query_on_one_line(repos, tmp_path):
    path, other = tmp_path / "warehouse.csv", tmp_path / "supplement.csv"
    path.touch()
    other.touch()
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), api_client(system) as api:
        first, second = await upload(api, path, 2), await upload(api, other, 1)
        case = await claim(system, api, first, extra_inputs=[f"file:{second['version_path']}"])
        one_sql = (f"SELECT period, gross::DECIMAL(12,2)-credits::DECIMAL(12,2) AS subtotal "
                   f"FROM shipments WHERE period = '{PERIOD}'")
        await query(case, one_sql)
        one_ref = outlet("warehouse", case.query_ref, "subtotal", 0, PERIOD)
        extra = await invoke(case, "data.connect", {"name": "supplement", "path": second["version_path"]})
        assert extra.status == "succeeded", extra.summary
        queried = await invoke(case, "data.query", {"sql": one_sql.replace("shipments", "supplement")})
        assert queried.status == "succeeded", queried.summary
        case.query_ref = re.search(r"(?m)^query_ref: (\S+)", queried.summary)[1]
        both_ref = outlet("supplement", case.query_ref, "subtotal", 0, PERIOD)

        async def versions(ref):
            data = await system.artifacts.read(ref["query_ref"], ACTOR)
            return set(json.loads(data.content)["source_versions"].values())

        first_sha, second_sha = first["sha256"], second["sha256"]
        assert await versions(one_ref) == {first_sha}
        assert await versions(both_ref) == {first_sha, second_sha}

        first_value = annotated(CURRENT, one_ref)
        second_value = annotated(OLD, both_ref)
        label = f"（数据版本 {first_sha}）"
        wrong = await verify_markdown(case, f"当前 {PERIOD} {first_value}、{second_value} {label}。")
        assert wrong.status == "failed" and "every query cited" in wrong.detail
        wrong_html = await render_brief(case, f"当前 {PERIOD} {{{{warehouse}}}}、{{{{supplement}}}} {label}。",
                                        [one_ref, both_ref])
        assert wrong_html.status == "failed" and "every query cited" in wrong_html.error.message

        correct_line = f"当前 {PERIOD} {first_value} {label}。"
        unlabelled = await verify_markdown(case, f"{correct_line} 查验串 {first_sha}。")
        assert unlabelled.status == "failed"
        correct = await verify_markdown(case,
                                        f"{correct_line}\n当前 {PERIOD} {second_value}（数据版本 {first_sha}、{second_sha}）。")
        assert correct.status == "passed", correct.detail


async def test_v4_keeps_its_original_number_path(repos, tmp_path):
    path = tmp_path / "warehouse.csv"
    path.touch()
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), api_client(system) as api:
        before = await upload(api, path, 1)
        case = await claim(system, api, before, version=4)
        await query(case, SQL + " ORDER BY period")
        ref = outlet("warehouse", case.query_ref, "subtotal", 1, PERIOD)
        good = f"{PERIOD} subtotal {annotated(OLD, ref)}."
        wrong = annotated(OLD, ref | {"period": OTHER})
        assert (await verify_markdown(case, good, version=4)).status == "passed"
        assert (await verify_markdown(case, f"{PERIOD} subtotal {wrong}.", version=4)).status == "failed"


async def test_structured_markdown_checks_current_cells_and_preserves_history(comparison):
    case = comparison
    rows, refs = comparison_rows(case, brief=True)
    current, = refs
    content = f"## Question\nWarehouse\n## Answer\n{rows}\n## Evidence\n{case.query_ref}"

    async def draft(text, bindings):
        return await invoke(case, "artifacts.write", {"name": "analysis", "content": text, "number_refs": bindings})

    for body, bindings, reason in [
        (content, [current | {"row": 9}], "reference_row"),
        (content, [current | {"row": 0}], "reference_period"),
        (content, [current | {"column": "missing"}], "reference_column"),
        (content, [current, current], "placeholder_binding"),
        (content.replace("{{reading}}", "{{reading}} {{reading}}"), refs, "placeholder_binding"),
        (content.replace("{{reading}}", "{{other}}"), refs, "placeholder_binding"),
        (content, [current | {"query_ref": case.archive["queries"][0]["query_ref"]}], "authorized query"),
    ]:
        rejected = await draft(body, bindings)
        assert rejected.status == "failed" and not rejected.artifact_refs
        assert reason in rejected.error.message and CURRENT not in rejected.error.message
    wrote = await draft(content, refs)
    assert wrote.status == "succeeded", wrote.error
    ref, = wrote.artifact_refs
    markdown = (await case.system.artifacts.read(ref, ACTOR)).content.decode()
    assert historic(case) in markdown and f"{CURRENT}<!-- da-ref:" in markdown
    candidate = CandidateResult(summary="Warehouse review.", artifact_refs={"analysis": ref},
                                evidence_refs=[case.query_ref], time_intent="compare", memory_refs=[case.memory_ref])
    verdict = await case.system.verifier.verify(candidate, case.task)
    assert verdict.status == "passed", verdict
    binding, = [check for check in verdict.checks if check.id == "delivery_evidence"]
    assert binding.evidence_refs == [case.query_ref]
