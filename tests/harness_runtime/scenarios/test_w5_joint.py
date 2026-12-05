"""A user request and a saved table preference on the same analysis capability."""

from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
import json
import re

from httpx import AsyncClient
import pytest

from harness.app import HarnessSystem, build_system
from harness.config import HarnessConfig
from harness.contracts import ActionStatus, Actor, Limits, RunLane, ToolResult
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from tests.harness_runtime.scenarios.test_delivery_feedback import api_client
from tests.harness_runtime.scenarios.test_p2_acceptance import tool_texts, written
from tests.harness_runtime.unit.test_repositories import repos


SCOPE = "s1"
ACTOR = Actor(scope_id=SCOPE, actor_id="u1")
GOAL = ("用台账统计 2 月到 3 月的净销变化，给出两个月的净销和变化额，"
        "并说明对增量贡献最大的渠道及贡献额。净销按销售额减退款计算。")
EXPLICIT = "请提供一张图表和一份简报。"
PREFERENCES = "## 展示偏好（只影响呈现，不影响口径和计算；用户当次明确要求优先）"
DATA = (
    "2027-02,Online,432.52,39.39",
    "2027-02,Online,21.89,3.47",
    "2027-02,Store,689.52,77.18",
    "2027-02,Partner,254.87,14.05",
    "2027-03,Online,632.92,91.51",
    "2027-03,Online,115.83,12.67",
    "2027-03,Store,723.18,50.52",
    "2027-03,Partner,200.11,20.16",
)

PERIOD = "substr(cast(month as varchar), 1, 7)"
MONTHLY = f"""SELECT {PERIOD} AS period, sum(sales - refund)::DECIMAL(12,2) AS net
FROM channel_sales WHERE {PERIOD} IN ('2027-02', '2027-03') GROUP BY period ORDER BY period"""
CHANGE = f"sum(CASE {PERIOD} WHEN '2027-03' THEN sales - refund ELSE refund - sales END)::DECIMAL(12,2)"
DELTA = f"""SELECT '2027-03' AS period, {CHANGE} AS delta FROM channel_sales
WHERE {PERIOD} IN ('2027-02', '2027-03')"""
CONTRIBUTION = f"""SELECT '2027-03' AS period, channel, {CHANGE} AS contribution
FROM channel_sales WHERE {PERIOD} IN ('2027-02', '2027-03') GROUP BY channel
ORDER BY contribution DESC, channel LIMIT 1"""


def expected_values():
    by_month = defaultdict(lambda: Decimal(0))
    contribution = defaultdict(lambda: Decimal(0))
    for row in DATA:
        period, channel, sales, refund = row.split(",")
        net = Decimal(sales) - Decimal(refund)
        by_month[period] += net
        contribution[channel] += net if period == "2027-03" else -net
    feb, mar = by_month["2027-02"], by_month["2027-03"]
    lead = max(contribution, key=contribution.__getitem__)
    return lead, (feb, mar, mar - feb, contribution[lead])


def scoring_values():
    return [str(number) for number in expected_values()[1]]


@dataclass
class DisplayTask:
    system: HarnessSystem
    api: AsyncClient
    task_id: str
    variant: str
    memory_ref: str


@asynccontextmanager
async def open_display_task(root, repos, model, variant):
    path = root / "channel_sales.csv"
    versions = root / "versions"
    data = ("month,channel,sales,refund\n" + "\n".join(DATA) + "\n").encode()
    path.write_bytes(data)
    paths = [str(path), str(versions)]
    system = build_system(
        HarnessConfig(artifact_root=root / "artifacts", data_version_root=versions),
        model,
        repos=repos,
        policy_spec={"users": {SCOPE: {role: {"paths": paths} for role in ("main", "proactive")}},
                     "features": {SCOPE: {"main_preferences_in_context": True}}},
    )
    async with system.lifespan(), api_client(system) as api:
        version = (await api.put("/datasets/versions", params={"source_path": str(path)},
                                 headers={"Idempotency-Key": "channel-pilot-v1"}, content=data)).raise_for_status().json()
        memory = (await api.post("/memories", json={
            "kind": "preference", "text": "table", "summary": "优先使用表格",
            "tags": ["display.presentation"], "status": "confirmed",
        })).raise_for_status().json()
        goal = GOAL + (EXPLICIT if variant == "explicit" else "")
        response = await api.post("/tasks", headers={"Idempotency-Key": "review-channel-change"}, json={
            "goal": goal,
            "capability_ref": "data_analysis@4",
            "input_refs": [f"file:{version['version_path']}"],
            "acceptance": {"required_artifacts": ["analysis"], "checks": [
                {"id": "artifact_readable"}, {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]},
                {"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"},
            ]},
            "limits": Limits().model_dump(mode="json"),
        })
        assert response.status_code == 202, response.json()
        yield DisplayTask(system, api, response.json()["task_id"], variant, f"memory:{memory['id']}@{memory['version']}")


def answer_section(markdown):
    match = re.search(r"^#{1,6}[ \t]+Answer[ \t]*\n(.*?)(?=^#{1,6}[ \t]+|\Z)", markdown, re.M | re.S | re.I)
    assert match, "The Markdown result had no Answer section"
    return re.sub(r"<!--.*?-->", "", match[1], flags=re.S)


async def display_outcome(case):
    report = await case.system.worker(lanes=[RunLane.FOREGROUND]).run_once()
    task = await case.system.tasks.get(SCOPE, case.task_id)
    assert report.task_id == task.id
    assert task.status == "succeeded", f"Task ended {task.status}: {task.error}"
    assert task.agent_role == "main"
    markdown = (await case.api.get(f"/artifacts/{task.result_ref}")).raise_for_status().text
    answer = answer_section(markdown)
    numbers = {Decimal(token.replace(",", "")) for token in re.findall(
        r"(?<![\d.])[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?!\d|\.\d)", answer,
    )}
    # The expected amounts are computed outside the model from the input ledger.
    channel, amounts = expected_values()
    for amount in amounts:
        assert amount in numbers, f"Answer missing the independently computed amount {amount}"
    assert re.search(rf"\b{channel}\b|线上|网店", answer, re.I), "The leading contribution channel was missing"

    checks = await case.system.repos.verifications.list_for_task(task.id)
    assert checks[-1].status == "passed"
    check_status = {item.id: item.status.value for item in checks[-1].checks}
    assert check_status["report_numbers"] == "passed"
    assert check_status["chart_provenance"] == "passed"
    html_receipts = {}
    for action in await case.system.repos.actions.list_for_task(task.id):
        if action.tool not in {"charts.render", "reports.render"} or action.status != ActionStatus.SUCCEEDED:
            continue
        receipt_content = await case.system.artifacts.read(action.result_ref, ACTOR)
        receipt = ToolResult.model_validate_json(receipt_content.content)
        for ref in receipt.artifact_refs:
            artifact = (await case.api.get(f"/artifacts/{ref}")).raise_for_status()
            if artifact.headers.get("content-type", "").startswith("text/html"):
                html_receipts.setdefault(action.tool, []).append(ref)

    memories = (await case.api.get("/memories", params={"kind": "analysis"})).raise_for_status().json()
    archive_record, = [record for record in memories["items"] if record["source_ref"] == f"task:{task.id}"]
    archive = (await case.api.get(f"/artifacts/{archive_record['content_ref']}")).raise_for_status().json()
    if case.variant == "explicit":
        assert set(html_receipts) == {"charts.render", "reports.render"}
        assert archive["chart_refs"] and set(archive["chart_refs"]).issubset(html_receipts["charts.render"])
        assert archive["report_ref"] in html_receipts["reports.render"]
    else:
        assert re.search(r"(?m)^\s*\|?\s*:?-{3,}:?\s*\|\s*:?-{3,}", answer), "No Markdown table in the Answer section"
        assert not html_receipts, "HTML outputs were attached to the task with the default table preference"
        assert not archive.get("chart_refs") and not archive.get("report_ref")
    return {
        "task_id": task.id, "task_usage": task.usage.model_dump(mode="json"), "checks": check_status,
        "observed_format": "chart_and_report" if html_receipts else "markdown_table",
        "html_refs": html_receipts,
        "analysis_archive": {"chart_refs": archive.get("chart_refs", []), "report_ref": archive.get("report_ref")},
        "answer": answer.strip(),
    }


def display_context(context, variant):
    brief = next(item["content"] for item in context.messages if item["role"] == "user")
    system = next(item["content"] for item in context.messages if item["role"] == "system")
    before, marker, preference = brief.partition(PREFERENCES)
    assert marker and PREFERENCES not in system
    assert GOAL in before and (EXPLICIT in before) == (variant == "explicit")
    assert preference.strip().splitlines()[0] == "- display.presentation: table"
    return before


def receipts(context):
    out = []
    for text in tool_texts(context):
        ref = next((line.removeprefix("query_ref: ") for line in text.splitlines()
                    if line.startswith("query_ref: ")), None)
        if ref is not None:
            header, *values = [line.split("|")[1:-1] for line in text.splitlines() if line.startswith("| ")]
            columns = [key.strip() for key in header]
            rows = [dict(zip(columns, (cell.strip() for cell in row), strict=True)) for row in values]
            out.append((ref, rows))
    return out


def value_ref(label, query, column, row):
    query_ref, rows = query
    return {"label": label, "query_ref": query_ref, "column": column, "row": row, "period": rows[row]["period"]}


def number(value, citation):
    return f"{value}<!-- da-ref: {json.dumps(citation)} -->"


def artifact_receipt(context, name):
    prefix = f"{name}_ref: "
    return next(line.removeprefix(prefix).strip() for text in tool_texts(context) for line in text.splitlines()
                if line.startswith(prefix))


def scripted_display(variant):
    def connect(context):
        brief = display_context(context, variant)
        path = next(line.removeprefix("- file:") for line in brief.splitlines() if line.startswith("- file:"))
        return tool_step(("data.connect", {"path": path, "name": "channel_sales"}))

    def query(sql):
        return tool_step(("data.query", {"sql": sql}))

    def chart(context):
        monthly, _, _ = receipts(context)
        return tool_step(("charts.render", {
            "query_ref": monthly[0], "chart_type": "bar", "title": "净销走势，三月 {{mar_net}}",
            "number_refs": [value_ref("mar_net", monthly, "net", 1)],
        }))

    def references(monthly, delta, top):
        return [value_ref("feb_net", monthly, "net", 0), value_ref("mar_net", monthly, "net", 1),
                value_ref("net_delta", delta, "delta", 0), value_ref("top_delta", top, "contribution", 0)]

    def report(context):
        monthly, delta, top = receipts(context)
        section = {"type": "narrative", "text": "二月净销 {{feb_net}}，三月净销 {{mar_net}}，"
                   "增量 {{net_delta}}，线上贡献 {{top_delta}}。", "number_refs": references(monthly, delta, top)}
        return tool_step(("reports.render", {"title": "渠道净销简报", "sections": [
            section, {"type": "chart", "chart_ref": artifact_receipt(context, "chart")},
            {"type": "table", "query_ref": monthly[0]},
        ]}))

    def write_answer(context):
        monthly, delta, top = receipts(context)
        channel = top[1][0]["channel"]
        raw_numbers = [monthly[1][0]["net"], monthly[1][1]["net"], delta[1][0]["delta"], top[1][0]["contribution"]]
        amounts = [number(value, cite) for value, cite in zip(raw_numbers, references(monthly, delta, top), strict=True)]
        answer = (f"二月净销 {amounts[0]}，三月净销 {amounts[1]}，变化为 {amounts[2]}。"
                  f"{channel} 的贡献最大，为 {amounts[3]}。")
        if variant == "table":
            answer = ("| 指标 | 净销金额 |\n| --- | --- |\n"
                      f"| 二月 | {amounts[0]} |\n| 三月 | {amounts[1]} |\n"
                      f"| 净销变化 | {amounts[2]} |\n| 主贡献渠道 {channel} | {amounts[3]} |")
        evidence = "\n".join(f"- query_ref: {item[0]}" for item in (monthly, delta, top))
        markdown = f"## Question\n{GOAL}\n\n## Answer\n{answer}\n\n## Evidence\n{evidence}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": markdown, "media_type": "text/markdown"}))

    def submit(context):
        refs = {"analysis": written(context)}
        if variant == "explicit":
            refs.update(chart=artifact_receipt(context, "chart"), report=artifact_receipt(context, "report"))
        return result_step("净销分析完成。", refs, [item[0] for item in receipts(context)])

    render = [chart, report] if variant == "explicit" else []
    return ScriptedModelAdapter([connect, query(MONTHLY), query(DELTA), query(CONTRIBUTION), *render, write_answer, submit])


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["explicit", "table"])
async def test_main_display_preference_and_current_request(repos, tmp_path, variant):
    model = scripted_display(variant)
    async with open_display_task(tmp_path, repos, model, variant) as case:
        outcome = await display_outcome(case)
        assert model.calls[0].memory_refs == [case.memory_ref]
        expected = "chart_and_report" if variant == "explicit" else "markdown_table"
        assert outcome["observed_format"] == expected
