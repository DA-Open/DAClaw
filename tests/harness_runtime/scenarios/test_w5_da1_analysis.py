"""DA-1 exercises new analysis outputs on the real task, tool and HTTP paths."""
from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from decimal import Decimal

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import (
    ActionStatus, ArtifactInput, CandidateResult, ExecutionContext, Limits, RunLane, TaskStatus, ToolCall,
    utcnow,
)
from harness.personal.analysis_types import BaselineBody, watch_candidates
from harness.results.checkers import analysis_artifacts
from harness.results.checkers.analysis_evidence import AnalysisEvidence
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.storage.postgres import PgRepositories

from ..fakes import ACTOR, Clock
from ..int1_kit import PilotScript
from ..unit.test_repositories import OTHER, repos
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_delivery_feedback import api_client
from .test_w4_http_ops import response_json

pytestmark = pytest.mark.asyncio

DATA_HEADER = "month,channel,gross,refund"
DATA_ROWS = (
    "2027-02,Web,983.45,41.32",
    "2027-02,Branch,537.42,32.54",
    "2027-02,Partner,283.46,12.18",
    "2027-03,Web,1511.79,79.20",
    "2027-03,Branch,636.52,41.08",
    "2027-03,Partner,291.32,11.96",
)
GOAL = ("统计 2027 年二月至三月净销变化，净销为毛销售额减退款。"
        "列出两期净销、差额和贡献最大的渠道及该渠道增量，给出图表和简报。")
TWO_MONTHS = (
    "SELECT month AS period, sum(gross::DECIMAL(16,2) - refund::DECIMAL(16,2)) AS net "
    "FROM receipts GROUP BY 1 ORDER BY 1"
)
MARCH = (
    "SELECT '2027-03' AS period, sum(gross::DECIMAL(16,2) - refund::DECIMAL(16,2)) AS march_net "
    "FROM receipts WHERE month = '2027-03'"
)
MARCH_AMOUNTS_AND_SHARE = (
    "WITH sales AS (SELECT month, channel, gross::DECIMAL(16,2) - refund::DECIMAL(16,2) AS net "
    "FROM receipts WHERE month = '2027-03') "
    "SELECT month AS period, sum(net) AS march_net, "
    "round(100 * sum(net) FILTER (WHERE channel = 'Web') / sum(net), 2) AS web_net_pct "
    "FROM sales GROUP BY month"
)
CHANGE = (
    "SELECT '2027-02 to 2027-03' AS period, "
    "sum(CASE month WHEN '2027-03' THEN 1 ELSE -1 END * (gross::DECIMAL(16,2) - refund::DECIMAL(16,2))) "
)
DELTA = CHANGE + "AS net_delta FROM receipts"
CONTRIBUTION = CHANGE + "AS contribution, channel FROM receipts GROUP BY channel ORDER BY contribution DESC LIMIT 1"
LIMITS = Limits(max_model_calls=16, max_tool_calls=22, max_total_tokens=85_000)


def ledger(version=1):
    rows = DATA_ROWS if version == 1 else tuple(row.replace("1511.79", "1687.01") for row in DATA_ROWS)
    return ("\n".join((DATA_HEADER, *rows)) + "\n").encode()


def independent_totals(data):
    amounts, changes = {}, {}
    for row in data.decode().splitlines()[1:]:
        month, channel, gross, refund = row.split(",")
        net = Decimal(gross) - Decimal(refund)
        amounts[month] = amounts.get(month, Decimal(0)) + net
        changes[channel] = changes.get(channel, Decimal(0)) + (net if month == "2027-03" else -net)
    leader = max(changes, key=changes.__getitem__)
    return amounts["2027-02"], amounts["2027-03"], amounts["2027-03"] - amounts["2027-02"], leader, changes[leader]


def outlet(label, ref, column, row, period):
    return {"label": label, "query_ref": ref, "column": column, "row": row, "period": period}


def annotated(value, reference):
    return f"{value}<!-- da-ref: {json.dumps(reference, ensure_ascii=False)} -->"


def rendered_ref(ctx, kind):
    prefix = f"{kind}_ref: "
    return next(line.removeprefix(prefix).strip() for text in reversed(tool_texts(ctx))
                for line in text.splitlines() if line.startswith(prefix))


def query_rows(ctx, query_ref):
    prefix = f"query_ref: {query_ref}"
    text = next(text for text in tool_texts(ctx) if prefix in text)
    rows = [line for line in text.splitlines() if line.startswith("| ")]
    return [[cell.strip() for cell in row.split("|")[1:-1]] for row in rows[1:]]


def analysis_script(path, *, retry=False, wrong_period=False):
    def connect(ctx):
        assert {"charts.render", "reports.render"}.issubset(spec.name for spec in ctx.tool_specs)
        return tool_step(("data.connect", {"path": str(path), "name": "receipts"}))

    def chart(ctx):
        if retry:
            assert any("missing_sale" in text and "query failed" in text for text in tool_texts(ctx))
        months, *_ = query_refs(ctx)
        headline = outlet("march", months, "net", 1, "2027-03")
        return tool_step(("charts.render", {
            "query_ref": months, "title": "March net {{march}}", "chart_type": "bar", "number_refs": [headline]
        }))

    def report(ctx):
        months, delta, lead, march = query_refs(ctx)
        return tool_step(("reports.render", {"title": "Net sales brief", "sections": [
            {"type": "narrative", "text": "March net {{march}}. Net increase {{delta}}.", "number_refs": [
                outlet("march", march, "march_net", 0, "2027-03"),
                outlet("delta", delta, "net_delta", 0, "2027-02 to 2027-03"),
            ]},
            {"type": "chart", "chart_ref": rendered_ref(ctx, "chart")},
            {"type": "table", "query_ref": lead},
        ]}))

    def write(ctx):
        months, delta, lead, march = query_refs(ctx)
        feb, mar = [row[1] for row in query_rows(ctx, months)]
        diff = query_rows(ctx, delta)[0][1]
        _, contribution, channel = query_rows(ctx, lead)[0]
        answer = [
            f"February net {annotated(feb, outlet('feb', months, 'net', 0, '2027-02'))}.",
            f"March net {annotated(feb if wrong_period else mar, outlet('mar', months, 'net', 1, '2027-03'))}.",
            f"Change {annotated(diff, outlet('delta', delta, 'net_delta', 0, '2027-02 to 2027-03'))}.",
            f"{channel} contributed {annotated(contribution, outlet('lead', lead, 'contribution', 0, '2027-02 to 2027-03'))}.",
        ]
        evidence = [f"- {ref}" for ref in (months, delta, lead, march)]
        text = "\n".join(("## Question", GOAL, "", "## Answer", *answer, "", "## Evidence", *evidence))
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": text}))

    def submit(ctx):
        return result_step("The analysis and requested files are ready.", {
            "analysis": written_artifact(ctx), "chart": rendered_ref(ctx, "chart"), "report": rendered_ref(ctx, "report"),
        }, query_refs(ctx))

    steps = [connect]
    if retry:
        steps.append(tool_step(("data.query", {"sql": "select missing_sale from receipts"})))
    steps.extend([tool_step(("data.query", {"sql": sql})) for sql in (TWO_MONTHS, DELTA, CONTRIBUTION, MARCH)])
    return ScriptedModelAdapter([*steps, chart, report, write, submit])


def make_system(tmp_path, repos, model, *, allowed=None, clock=utcnow):
    paths = [str(tmp_path)] if allowed is None else allowed
    return build_system(HarnessConfig(artifact_root=tmp_path / "artifacts", data_version_root=tmp_path / "versions"),
                        model, repos=repos, clock=clock, policy_spec={"users": {
                            ACTOR.scope_id: {role: {"paths": paths} for role in ("main", "proactive")},
                            OTHER.scope_id: {role: {"paths": paths} for role in ("main", "proactive")},
                        }})


async def post_analysis(api, path, key="analysis", *, version=4, require_html=True, background=True):
    checks = [{"id": "artifact_readable"}, {"id": "query_evidence"},
              {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]}]
    if version == 4:
        checks.extend([{"id": "chart_provenance"}, {"id": "report_numbers"}])
    response = await api.post("/tasks", headers={"Idempotency-Key": key}, json={
        "goal": GOAL, "capability_ref": f"data_analysis@{version}", "prefer_background": background,
        "input_refs": [f"file:{path}"], "limits": LIMITS.model_dump(mode="json"),
        "acceptance": {"required_artifacts": ["analysis", "chart", "report"] if require_html else ["analysis"],
                       "checks": checks},
    })
    assert response.status_code == 202, response.text
    return response.json()


async def snapshots(api, path):
    async def upload(version):
        return await response_json(api.put("/datasets/versions", params={"source_path": str(path)},
                                           headers={"Idempotency-Key": f"release-v{version}"}, content=ledger(version)))
    return await upload(1), upload


async def published_archive(api, task_id):
    memories = await response_json(api.get("/memories", params={"kind": "analysis"}))
    record, = [row for row in memories["items"] if row["source_ref"] == f"task:{task_id}"]
    body = await response_json(api.get(f"/artifacts/{record['content_ref']}"))
    return f"memory:{record['id']}@{record['version']}", body


async def ratings(repos, task_id):
    verification = (await repos.verifications.list_for_task(task_id))[-1]
    return {check.id: check for check in verification.checks}


@pytest.mark.parametrize("retry", [False, True], ids=["main", "retry-first-query"])
async def test_da1_main_background_html_and_numeric_outlet(repos, tmp_path, retry):
    path = tmp_path / "retail_ledger.csv"
    path.write_bytes(ledger())
    model = analysis_script(path, retry=retry)
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        queued = await post_analysis(api, path)
        worker_report = await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, queued["task_id"])
        assert worker_report.task_id == task.id
        assert task.status == "succeeded", task.error
        assert queued["agent_role"] == "main" and queued["run_lane"] == "background"
        assert task.usage.model_calls == 9 + int(retry)
        assert task.usage.tool_calls == 8 + int(retry)
        assert not task.usage.exceeded(LIMITS)

        checks = await ratings(repos, task.id)
        assert checks["chart_provenance"].status == "passed" and checks["report_numbers"].status == "passed"
        _, archive = await published_archive(api, task.id)
        chart, = archive["chart_refs"]
        assert archive["report_ref"]
        feb, mar, diff, channel, lift = independent_totals(ledger())
        answer = (await api.get(f"/artifacts/{task.result_ref}")).raise_for_status().text
        for answer_part in (str(feb), str(mar), str(diff), channel, str(lift)):
            assert answer_part in answer
        for ref in (chart, archive["report_ref"]):
            html = await api.get(f"/artifacts/{ref}")
            assert html.status_code == 200 and html.headers["content-type"].startswith("text/html")
            assert "ch.setOption(" in html.text and "<script src=" not in html.text
            assert str(mar) in html.text
        assert archive["queries"][0]["row_count"] == 2
        assert watch_candidates(BaselineBody.model_validate(archive).queries)[0].monitorable is False
        trace = await response_json(api.get(f"/tasks/{task.id}/trace"))
        assert any(item["type"] == "verification_recorded" and item["status"] == "passed" for item in trace["steps"])
        actions = await repos.actions.list_for_task(task.id)
        if retry:
            attempts = [action.status for action in actions if action.tool == "data.query"]
            assert attempts == [ActionStatus.FAILED] + [ActionStatus.SUCCEEDED] * 4

    revoked = make_system(tmp_path, repos, ScriptedModelAdapter(), allowed=[])
    async with revoked.lifespan(), api_client(revoked) as api:
        for ref in (chart, archive["report_ref"]):
            assert (await api.get(f"/artifacts/{ref}")).status_code == 404


@pytest.mark.parametrize("outlet_kind", ["markdown-wrong-period", "chart-stale-series", "report-stale-narrative"])
async def test_da1_wrong_numbers_are_rejected(repos, tmp_path, monkeypatch, outlet_kind):
    path = tmp_path / "retail_ledger.csv"
    path.write_bytes(ledger())
    model = analysis_script(path, wrong_period=outlet_kind == "markdown-wrong-period")
    system = make_system(tmp_path, repos, model)
    put = system.artifacts.put
    feb, mar, *_ = independent_totals(ledger())
    expected = "chart_provenance" if outlet_kind == "chart-stale-series" else "report_numbers"

    async def replace_after_render(artifact: ArtifactInput):
        if artifact.name.startswith("chart/") and outlet_kind == "chart-stale-series":
            head, marker, script = artifact.content.partition(b"ch.setOption(")
            assert marker and str(mar).encode() in script
            artifact = artifact.model_copy(update={"content": head + marker
                                                  + script.replace(str(mar).encode(), str(feb).encode(), 1)})
        if artifact.name.startswith("report/") and outlet_kind == "report-stale-narrative":
            before = f"March net {mar}".encode()
            assert before in artifact.content
            artifact = artifact.model_copy(update={"content": artifact.content.replace(
                before, f"March net {feb}".encode(), 1)})
        return await put(artifact)

    monkeypatch.setattr(system.artifacts, "put", replace_after_render)
    async with system.lifespan(), api_client(system) as api:
        task = await post_analysis(api, path)
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        row = await system.tasks.get(ACTOR.scope_id, task["task_id"])
        assert row.status == "failed", row.error
        failed_check = (await ratings(repos, row.id))[expected]
        assert failed_check.status == "failed"
        if outlet_kind == "chart-stale-series":
            assert "does not match the series rendered from its query CSV" in failed_check.detail


async def test_da1_reclaimed_task_detects_changed_renderer_with_same_query(repos, tmp_path, monkeypatch):
    path = tmp_path / "retail_ledger.csv"
    path.write_bytes(ledger())
    clock = Clock()

    def chart(ctx):
        query_ref, = query_refs(ctx)
        return tool_step(("charts.render", {"query_ref": query_ref, "title": "Monthly net"}))

    def write(ctx):
        query_ref, = query_refs(ctx)
        march = query_rows(ctx, query_ref)[1][1]
        answer = annotated(march, outlet("march", query_ref, "net", 1, "2027-03"))
        return tool_step(("artifacts.write", {
            "name": "analysis", "media_type": "text/markdown",
            "content": f"## Question\nMonthly net\n## Answer\nMarch net {answer}.\n## Evidence\n{query_ref}",
        }))

    old_model = ScriptedModelAdapter([
        tool_step(("data.connect", {"path": str(path), "name": "receipts"})),
        tool_step(("data.query", {"sql": TWO_MONTHS})),
        chart, write, asyncio.CancelledError(),
    ])
    old_system = make_system(tmp_path, repos, old_model, clock=clock)
    async with old_system.lifespan(), api_client(old_system) as api:
        started = await post_analysis(api, path, require_html=False)
        with pytest.raises(asyncio.CancelledError):
            await old_system.worker(lanes=[RunLane.BACKGROUND], worker_id="old").run_once()
        stopped = await old_system.tasks.get(ACTOR.scope_id, started["task_id"])
        assert stopped.status is TaskStatus.RUNNING and stopped.checkpoint_ref
        actions = await repos.actions.list_for_task(stopped.id)
        evidence = AnalysisEvidence(stopped, old_system.artifacts, repos.artifacts, actions)
        query_ref, = await evidence.receipts("data.query")
        chart_ref, = await evidence.receipts("charts.render")
        _, chart_receipt = (await evidence.receipts("charts.render"))[chart_ref]
        old_version = chart_receipt.data["renderer_version"]
        assert old_version == analysis_artifacts._chart_renderer_version()

    # Simulate an ECharts upgrade while a task is between chart creation and verification.
    new_js = tmp_path / "echarts-next.js"
    new_js.write_text("/* Different bundled ECharts version for the test. */", encoding="utf-8")
    monkeypatch.setattr(analysis_artifacts.viz, "_ECHARTS_PATH", new_js)
    assert analysis_artifacts._chart_renderer_version() != old_version

    def submit(ctx):
        assert ctx.checkpoint and ctx.checkpoint.stage == "tools_completed"
        assert query_refs(ctx) == [query_ref]
        assert rendered_ref(ctx, "chart") == chart_ref
        return result_step("Analysis ready.", {"analysis": written_artifact(ctx), "chart": chart_ref}, [query_ref])

    def unexpected_render(*args, **kwargs):
        pytest.fail("a version mismatch should be diagnosed before re-rendering the old chart")

    monkeypatch.setattr(analysis_artifacts.viz, "render_chart_html", unexpected_render)
    current = make_system(tmp_path, repos, ScriptedModelAdapter([submit]), clock=clock)
    clock.advance(old_system.config.lease_ttl_sec + 1)
    async with current.lifespan():
        assert await current.scheduler.tick() == 1
        outcome = await current.worker(lanes=[RunLane.BACKGROUND], worker_id="new").run_once()
        assert outcome.committed and outcome.status is TaskStatus.FAILED
        assert outcome.task_id == stopped.id and outcome.attempt_id != stopped.current_attempt_id
        assert {action.id for action in await repos.actions.list_for_task(stopped.id)} == {
            action.id for action in actions
        }
        checks = await ratings(repos, outcome.task_id)
        assert checks["query_evidence"].status == "passed"
        assert checks["report_numbers"].status == "passed"
        assert checks["chart_provenance"].status == "failed"
        assert "chart renderer version differs" in checks["chart_provenance"].detail


async def invoke(system, lease, actor, tool, logical_key, **args):
    context = ExecutionContext(lease=lease, actor=actor, agent_role="main", run_lane=RunLane.FOREGROUND)
    return await system.gateway.invoke(context, ToolCall(tool=tool, args=args, logical_key=logical_key))


async def claim(system, api, path, key):
    queued = await post_analysis(api, path, key, require_html=False, background=False)
    lease = await system.tasks.claim(key, [RunLane.FOREGROUND])
    assert lease.task_id == queued["task_id"]
    return lease


async def query(system, lease, actor, path, *, sql=TWO_MONTHS):
    connected = await invoke(system, lease, actor, "data.connect", "connect", path=str(path), name="receipts")
    assert connected.status == "succeeded", connected
    queried = await invoke(system, lease, actor, "data.query", "query", sql=sql)
    assert queried.status == "succeeded", queried
    return queried.artifact_refs[0]


@pytest.mark.parametrize("statement", [
    pytest.param("三月净销一万二千元。", id="amount"),
    pytest.param("三月净销一万二千。", id="amount-without-unit"),
    pytest.param("三月 Web 渠道占净销三成。", id="share"),
    pytest.param("三成订单来自线上", id="share-order-noun"),
    pytest.param("线上渠道占三成份额", id="share-fraction-noun"),
    pytest.param("三成交易量来自线上", id="share-trade-noun"),
    pytest.param("目前三成订单来自线上", id="share-after-current-time"),
    pytest.param("其中三成为新客", id="share-before-predicate"),
    pytest.param("目前三成交易量来自线上", id="share-after-current-time-with-trade"),
    pytest.param("三月 Web 渠道占净销三成不变。", id="share-described-as-unchanged"),
    pytest.param("三月 Web 渠道占净销百分之三十。", id="percent"),
])
async def test_da1_chinese_quantitative_claim_requires_digits_and_reference(repos, tmp_path, statement):
    path = tmp_path / "retail_ledger.csv"
    path.write_bytes(ledger())
    system = make_system(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), api_client(system) as api:
        lease = await claim(system, api, path, "chinese-quantity")
        query_ref = await query(system, lease, ACTOR, path, sql=MARCH_AMOUNTS_AND_SHARE)
        csv_ref = json.loads((await system.artifacts.read(query_ref, ACTOR)).content)["csv_ref"]
        csv = (await system.artifacts.read(csv_ref, ACTOR)).content
        assert csv.splitlines() == [b"period,march_net,web_net_pct", b"2027-03,2307.39,62.09"]

        analysis = await invoke(system, lease, ACTOR, "artifacts.write", "write",
                                name="analysis", media_type="text/markdown",
                                content=f"## Question\n三月净销如何？\n## Answer\n{statement}\n## Evidence\n{query_ref}")
        assert analysis.status == "succeeded", analysis
        task = await system.tasks.get(ACTOR.scope_id, lease.task_id)
        verification = await system.verifier.verify(CandidateResult(
            summary="Analysis", artifact_refs={"analysis": analysis.artifact_refs[0]}, evidence_refs=[query_ref]), task)
        check, = [check for check in verification.checks if check.id == "report_numbers"]
        brief = await invoke(system, lease, ACTOR, "reports.render", "brief", title="净销简报",
                             sections=[{"type": "narrative", "text": statement}])
        assert (check.status, brief.status) == ("failed", "failed"), (
            check.status, brief.status, check.detail, brief.error,
        )
        assert "Arabic digits" in check.detail and "query cell" in check.detail
        assert not brief.artifact_refs
        assert "Arabic digits" in brief.error.message and "query cell" in brief.error.message


async def test_da1_cited_amount_with_ordinary_chinese_passes_in_markdown_and_brief(repos, tmp_path):
    path = tmp_path / "retail_ledger.csv"
    path.write_bytes(ledger())
    system = make_system(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), api_client(system) as api:
        lease = await claim(system, api, path, "cited-chinese-amount")
        query_ref = await query(system, lease, ACTOR, path)
        reference = outlet("march", query_ref, "net", 1, "2027-03")
        amount = independent_totals(ledger())[1]
        answer = f"第一季度中，统计口径一成不变，三月一共实现净销 {annotated(amount, reference)} 元。"
        analysis = await invoke(system, lease, ACTOR, "artifacts.write", "write",
                                name="analysis", media_type="text/markdown",
                                content=f"## Question\n三月净销如何？\n## Answer\n{answer}\n## Evidence\n{query_ref}")
        assert analysis.status == "succeeded", analysis
        brief = await invoke(system, lease, ACTOR, "reports.render", "brief", title="净销简报", sections=[
            {"type": "narrative", "text": "第一季度中，三月一共实现净销 {{march}} 元。",
             "number_refs": [reference]},
        ])
        assert brief.status == "succeeded", brief
        brief_ref, = brief.artifact_refs
        task = await system.tasks.get(ACTOR.scope_id, lease.task_id)
        verification = await system.verifier.verify(CandidateResult(
            summary="第一季度的净销分析",
            artifact_refs={"analysis": analysis.artifact_refs[0], "report": brief_ref},
            evidence_refs=[query_ref],
        ), task)
        check, = [check for check in verification.checks if check.id == "report_numbers"]
        assert check.status == "passed", check.detail
        assert set(check.evidence_refs) == {query_ref, brief_ref}


@pytest.mark.parametrize("statement", [
    pytest.param("三月净销 {{net}} 万元。", id="cited-amount-in-wan-yuan"),
    pytest.param("金额单位：万元", id="currency-unit-label"),
    pytest.param("按零成本标签分组", id="zero-cost-label"),
    pytest.param("零成交渠道清单", id="zero-trade-list"),
    pytest.param("前三成交渠道", id="top-trade-ranking"),
    pytest.param("周一成交量最高", id="weekday-and-turnover"),
])
async def test_da1_quantity_boundaries_pass_in_markdown_and_brief(repos, tmp_path, statement):
    path = tmp_path / "revenue.csv"
    path.write_text("period,net_yuan\n2027-03,120000\n", encoding="utf-8")
    system = make_system(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), api_client(system) as api:
        lease = await claim(system, api, path, "quantity-boundaries")
        query_ref = await query(system, lease, ACTOR, path, sql=(
            "SELECT period, CAST(net_yuan / 10000 AS DECIMAL(16,0)) AS net_wan FROM receipts"
        ))
        has_amount = "{{net}}" in statement
        reference = outlet("net", query_ref, "net_wan", 0, "2027-03")
        answer = statement.replace("{{net}}", annotated(12, reference))
        analysis = await invoke(system, lease, ACTOR, "artifacts.write", "write",
                                name="analysis", media_type="text/markdown",
                                content=f"## Question\n三月净销如何？\n## Answer\n{answer}\n## Evidence\n{query_ref}")
        assert analysis.status == "succeeded", analysis
        task = await system.tasks.get(ACTOR.scope_id, lease.task_id)
        verification = await system.verifier.verify(CandidateResult(
            summary="Analysis", artifact_refs={"analysis": analysis.artifact_refs[0]}, evidence_refs=[query_ref]), task)
        check, = [check for check in verification.checks if check.id == "report_numbers"]

        brief = await invoke(system, lease, ACTOR, "reports.render", "brief", title="净销简报", sections=[
            {"type": "narrative", "text": statement, "number_refs": [reference] if has_amount else []},
        ])
        assert (check.status, brief.status) == ("passed", "succeeded"), (check.detail, brief.error)
        assert check.evidence_refs == ([query_ref] if has_amount else [])
        brief_ref, = brief.artifact_refs
        metadata = await repos.artifacts.get(ACTOR.scope_id, brief_ref)
        assert metadata.source_refs == ([query_ref] if has_amount else [])
        html = (await system.artifacts.read(brief_ref, ACTOR)).content.decode()
        assert statement.replace("{{net}}", "12") in html


@pytest.mark.parametrize(("first_sql", "another_sql", "statement", "expected"), [
    pytest.param(
        "SELECT period, net, orders FROM receipts WHERE period = '2027-03'", None,
        "三月净销为 12 元", ("failed", "failed"),
        id="same-period-different-columns",
    ),
    pytest.param(
        "SELECT period, net FROM receipts WHERE period = '2027-03'",
        "SELECT period, orders FROM receipts WHERE period = '2027-03'",
        "三月净销为 12 元", ("failed", "failed"),
        id="same-period-only-orders-listed",
    ),
    pytest.param(
        "SELECT period, net, net AS reported_net FROM receipts WHERE period = '2027-03'", None,
        "三月净销为 2307.39 元", ("failed", "failed"),
        id="same-period-identical-values",
    ),
    pytest.param(
        "SELECT period, net FROM receipts ORDER BY period", None,
        "三月净销为 2307.39 元", ("passed", "succeeded"),
        id="one-cell-in-stated-period",
    ),
])
async def test_da1_uncited_numbers_require_one_candidate_cell_in_stated_period(
    repos, tmp_path, first_sql, another_sql, statement, expected,
):
    path = tmp_path / "monthly_metrics.csv"
    path.write_text("period,net,orders\n2027-02,1718.29,7\n2027-03,2307.39,12\n", encoding="utf-8")
    system = make_system(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), api_client(system) as api:
        lease = await claim(system, api, path, "uncited-numbers")
        listed_ref = await query(system, lease, ACTOR, path, sql=first_sql)
        if another_sql:
            second = await invoke(system, lease, ACTOR, "data.query", "other-query", sql=another_sql)
            assert second.status == "succeeded", second
            listed_ref = second.artifact_refs[0]

        analysis = await invoke(system, lease, ACTOR, "artifacts.write", "write",
                                name="analysis", media_type="text/markdown",
                                content=f"## Question\n三月净销如何？\n## Answer\n{statement}\n## Evidence\n{listed_ref}")
        assert analysis.status == "succeeded", analysis
        task = await system.tasks.get(ACTOR.scope_id, lease.task_id)
        verification = await system.verifier.verify(CandidateResult(
            summary="Analysis", artifact_refs={"analysis": analysis.artifact_refs[0]}, evidence_refs=[listed_ref]), task)
        check, = [check for check in verification.checks if check.id == "report_numbers"]
        brief = await invoke(system, lease, ACTOR, "reports.render", "brief", title="净销简报",
                             sections=[{"type": "narrative", "text": statement}])
        assert (check.status, brief.status) == expected, (check.status, brief.status, check.detail, brief.error)

        if check.status == "passed":
            assert check.evidence_refs == [listed_ref]
            brief_ref, = brief.artifact_refs
            metadata = await repos.artifacts.get(ACTOR.scope_id, brief_ref)
            assert metadata.source_refs == [listed_ref]
            without_shortlist = await system.verifier.verify(CandidateResult(
                summary="Analysis", artifact_refs={"analysis": analysis.artifact_refs[0]}), task)
            number_check, = [check for check in without_shortlist.checks if check.id == "report_numbers"]
            assert number_check.status == "passed" and number_check.evidence_refs == [listed_ref]
        else:
            assert not brief.artifact_refs
            for message in (check.detail, brief.error.message):
                assert "da-ref" in message and "number_refs" in message


async def test_da1_rejects_query_from_prior_dataset_version_in_same_task(repos, tmp_path):
    path = tmp_path / "retail_ledger.csv"
    path.write_bytes(ledger())
    system = make_system(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), api_client(system) as api:
        v1, upload = await snapshots(api, path)
        v2 = await upload(2)
        assert v1["sha256"] != v2["sha256"]
        lease = await claim(system, api, v2["version_path"], "frozen-v2")
        query_ref = await query(system, lease, ACTOR, v2["version_path"])
        current_record = json.loads((await system.artifacts.read(query_ref, ACTOR)).content)
        assert current_record["source_versions"] == {v2["version_path"]: v2["sha256"]}
        old_source = await invoke(system, lease, ACTOR, "data.connect", "connect-old",
                                  path=v1["version_path"], name="old_receipts")
        assert old_source.status == "succeeded", old_source
        old_result = await invoke(system, lease, ACTOR, "data.query", "query-old",
                                  sql=TWO_MONTHS.replace("FROM receipts", "FROM old_receipts"))
        assert old_result.status == "succeeded", old_result
        old_query = old_result.artifact_refs[0]
        outcome = await invoke(system, lease, ACTOR, "charts.render", "old", query_ref=old_query, title="Net sales")
        assert outcome.status == "failed", outcome
        assert not outcome.artifact_refs
        body = "## Answer\n" + annotated(independent_totals(ledger())[1],
                                           outlet("march", old_query, "net", 1, "2027-03"))
        analysis = await system.artifacts.put(ArtifactInput(scope_id=ACTOR.scope_id, task_id=lease.task_id,
                                                           name="analysis", media_type="text/markdown", content=body.encode()))
        task = await system.tasks.get(ACTOR.scope_id, lease.task_id)
        verification = await system.verifier.verify(CandidateResult(
            summary="Analysis", artifact_refs={"analysis": analysis.id}, evidence_refs=[old_query]), task)
        report_check, = [check for check in verification.checks if check.id == "report_numbers"]
        assert report_check.status == "failed"
        assert "version" in report_check.detail.lower()

        answer = f"March net {independent_totals(ledger(2))[1]}."
        current_analysis = await invoke(system, lease, ACTOR, "artifacts.write", "write-current",
                                       name="analysis", media_type="text/markdown",
                                       content=f"## Question\nMarch net sales\n## Answer\n{answer}\n## Evidence\n{query_ref}")
        assert current_analysis.status == "succeeded", current_analysis
        task = await system.tasks.get(ACTOR.scope_id, lease.task_id)
        verification = await system.verifier.verify(CandidateResult(
            summary="Analysis", artifact_refs={"analysis": current_analysis.artifact_refs[0]}, evidence_refs=[query_ref]),
            task)
        report_check, = [check for check in verification.checks if check.id == "report_numbers"]
        brief = await invoke(system, lease, ACTOR, "reports.render", "current-brief", title="Net sales brief",
                             sections=[{"type": "narrative", "text": answer}])
        assert (report_check.status, brief.status) == ("passed", "succeeded"), (report_check.detail, brief.error)
        assert report_check.evidence_refs == [query_ref]
        brief_ref, = brief.artifact_refs
        assert (await repos.artifacts.get(ACTOR.scope_id, brief_ref)).source_refs == [query_ref]


async def test_da1_report_fallback_matches_period_and_render_refuses_capped_queries(repos, tmp_path):
    path = tmp_path / "retail_ledger.csv"
    path.write_bytes(ledger())
    system = make_system(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), api_client(system) as api:
        lease = await claim(system, api, path, "render-gates")
        query_ref = await query(system, lease, ACTOR, path)
        feb, mar, *_ = independent_totals(ledger())

        async def report(key, value):
            return await invoke(system, lease, ACTOR, "reports.render", key, title="Net sales brief", sections=[
                {"type": "narrative", "text": f"March net {value}."},
            ])

        wrong = await report("wrong", feb)
        assert wrong.status == "failed" and not wrong.artifact_refs
        assert "same-period evidence" in wrong.error.message
        correct = await report("correct", mar)
        assert correct.status == "succeeded"
        metadata = await repos.artifacts.get(ACTOR.scope_id, correct.artifact_refs[0])
        assert metadata.source_refs == [query_ref]

        capped = await invoke(system, lease, ACTOR, "data.query", "cap",
                              sql="SELECT range AS net FROM range(10001)")
        assert capped.status == "succeeded"
        refused = await invoke(system, lease, ACTOR, "charts.render", "render-cap",
                               query_ref=capped.artifact_refs[0], title="Capped")
        assert refused.status == "failed" and not refused.artifact_refs
        assert "regroup or narrow" in refused.error.message


async def test_da1_concurrent_scopes_and_other_task_refs_are_isolated(repos, tmp_path):
    path = tmp_path / "retail_ledger.csv"
    path.write_bytes(ledger())
    system = make_system(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), api_client(system) as api:
        first = await claim(system, api, path, "first")
        api.headers["Authorization"] = "Bearer other"
        second = await claim(system, api, path, "second")
        refs = await asyncio.gather(query(system, first, ACTOR, path), query(system, second, OTHER, path))
        rendered = await asyncio.gather(*[
            invoke(system, lease, actor, "charts.render", "chart", query_ref=ref, title="Net sales")
            for lease, actor, ref in zip((first, second), (ACTOR, OTHER), refs, strict=True)
        ])
        chart_a, chart_b = [outcome.artifact_refs[0] for outcome in rendered]
        assert chart_a != chart_b
        assert (await api.get(f"/artifacts/{chart_a}")).status_code == 404
        assert (await api.get(f"/artifacts/{chart_b}")).status_code == 200

        api.headers["Authorization"] = "Bearer owner"
        third = await claim(system, api, path, "third")
        for index, ref in enumerate(refs):
            refused = await invoke(system, third, ACTOR, "charts.render", f"foreign-{index}",
                                   query_ref=ref, title="Net sales")
            assert refused.status == "failed" and not refused.artifact_refs
        assert (await api.get(f"/artifacts/{chart_a}")).status_code == 200
        assert (await api.get(f"/artifacts/{chart_b}")).status_code == 404


@pytest.mark.parametrize("version", [2, 4], ids=["v2-legacy", "v4-full-archive"])
async def test_da1_archive_cold_restart_and_explicit_metric_recompute(repos, tmp_path, version):
    path = tmp_path / "retail_ledger.csv"
    path.write_bytes(ledger())
    pilot = PilotScript()
    if version == 2:
        pilot.analysis([path], [MARCH.replace("receipts", "retail_ledger")])
    system = make_system(tmp_path, repos, pilot.model if version == 2 else analysis_script(path))
    async with system.lifespan(), api_client(system) as api:
        v1, _ = await snapshots(api, path)
        queued = await post_analysis(api, path, version=version, require_html=version == 4)
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, queued["task_id"])
        assert task.status == "succeeded", task.error
        baseline_ref, original = await published_archive(api, task.id)
        restored = BaselineBody.model_validate(original)
        if version == 2:
            assert "chart_refs" not in original and "report_ref" not in original
            assert restored.chart_refs == [] and restored.report_ref is None
        else:
            assert len(restored.chart_refs) == 1 and restored.report_ref
        serialized = restored.model_dump(mode="json")
        assert ("chart_refs" in serialized) == ("report_ref" in serialized) == (version == 4)
        assert restored.sources[0].sha256 == v1["sha256"]

    async with AsyncExitStack() as restart:
        durable_repos = repos
        if isinstance(repos, PgRepositories):
            dsn = repos.engine.url.render_as_string(hide_password=False)
            durable_repos = PgRepositories.from_dsn(dsn)
            restart.push_async_callback(durable_repos.close)
        restarted = make_system(tmp_path, durable_repos, pilot.model)
        await restart.enter_async_context(restarted.lifespan())
        api = await restart.enter_async_context(api_client(restarted))
        assert await published_archive(api, task.id) == (baseline_ref, original)
        choices = await response_json(api.get("/subscriptions/watch-candidates", params={"baseline_ref": baseline_ref}))
        picked, = [option for option in choices if "march_net" in option["numeric_columns"]]
        await response_json(api.post("/subscriptions", json={
            "goal": "跟踪三月净销", "subject_ref": str(path), "resources": [str(path)], "delivery_mode": "notify",
            "event_filter": {"kind": "source_changed"}, "capability_ref": "analysis_watch@1", "baseline_ref": baseline_ref,
            "watch": {"query_index": picked["query_index"], "column": "march_net", "min_relative_change": 0.01},
            "quiet_hours": [0, 0],
        }))
        pilot.watch(restarted.clock)
        v2 = await response_json(api.put("/datasets/versions", params={"source_path": str(path)},
                                         headers={"Idempotency-Key": "release-v2"}, content=ledger(2)))
        watch, = v2["tasks"]
        await restarted.worker(lanes=[RunLane.BACKGROUND]).run_once()
        watched = await restarted.tasks.get(ACTOR.scope_id, watch["task_id"])
        assert watched.status is TaskStatus.SUCCEEDED, watched.error
        decision = await response_json(api.get(f"/artifacts/{watched.result_ref}"))
        selected, = decision["claims"]
        assert selected["column"] == "march_net"
        assert (selected["old"], selected["new"]) == pytest.approx(
            (float(independent_totals(ledger())[1]), float(independent_totals(ledger(2))[1])))
