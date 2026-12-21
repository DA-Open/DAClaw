"""Check grouped comparisons and report bindings against authorized result rows."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from harness.analysis_cohorts import cohort_limits
from harness.results.checkers.analysis_artifacts import bind_markdown
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_time import allowed_time_intents

from .test_analysis_plan import PLAN_KIND, notice, turn
from .test_analysis_repeat_bindings import monthly


def projection(header, rows, **overrides):
    return dict(columns=header.split(","), row_count=len(rows), csv="\n".join([header, *rows])) | overrides


@pytest.mark.parametrize("other,expected", [
    ("control,K9,2026-03-03", {"shared_observations"}),
    ("control,K9,2026-03-03 00:00:00", {"shared_observations"}),
    ("control,K9,2026-03-03 09:00:00", {"shared_members"}),
    ("control,K9,2026-03-04", {"shared_members"}),
    ("control,K9,not-a-date", {"shared_members"}),
    ("control,K99,2026-03-03", set()),
    ("case,K9,2026-03-03", set()),
])
def test_group_overlap_preserves_the_observation_grain(other, expected):
    result = projection("cohort,customer_id,snapshot_date", ["case,K9,2026-03-03", other])
    assert cohort_limits(result) == expected
    for override in ({"capped": True}, {"row_count": 3}, {"science": {"spec": {}}},
                     {"csv": result["csv"] + ",unexpected"}, {"columns": ["arm", "id", "Date"]}):
        assert not cohort_limits(result | override)


def test_shared_members_use_exact_list_elements_and_do_not_mix_namespaces():
    columns = "segment,product_ids,store_ids"
    rows = ['first,"SKU0029, SKU0134",S07', 'second,"SKU002, SKU013",SKU0029']
    assert not cohort_limits(projection(columns, rows))
    assert cohort_limits(projection(columns, rows + ["third,SKU0134,"])) == {"shared_members"}
    assert not cohort_limits(projection(columns, rows + ["third,SKU0134...,"]))
    assert not cohort_limits(projection("grp,comments", ["one,SKU0029", "two,SKU0029"]))


def test_aggregate_projection_does_not_imply_overlap_or_independence():
    assert cohort_limits(projection("cohort,n", ["red,17", "blue,4"])) == {"aggregate_groups"}
    assert not cohort_limits(projection("cohort,n", ["red,17", "red,4"]))
    assert not cohort_limits(projection("cohort,n", ["red,17", "blue,4"], capped=True))
    assert not cohort_limits(projection("cohort,customer_id,n", ["red,C1,1", "blue,C2,1"]))
    cue = "Comparison limits: aggregate_groups\nSQL inputs: s | n\n2 rows; showing 2. Columns: cohort, n"
    response = notice(list(turn(cue, label="")), "Predict operational delays.")
    assert "check membership" in response and "appear across groups" not in response


def test_fact_read_and_failed_report_do_not_replace_current_evidence():
    history = [{"role": "tool", "name": "memory.read", "content":
                'status: succeeded\n{"kind":"fact","text":"historical"}\naction: x'}]
    assert "Connect inputs" in notice(history)
    error = {"role": "tool", "name": "artifacts.write", "is_error": True,
             "content": "status: failed\n[period_mismatch] private data"}
    text = notice([*turn("3 rows; showing 3. Columns: period,amount"), error])
    assert "AS period" in text and "private data" not in text


def test_review_responds_only_to_the_tool_header_once():
    goal = "Can we forecast customer churn?"
    body = "Comparison limits: shared_observations\nSQL inputs: logs | id,date\n3 rows; showing 3. Columns: id, date"
    history = list(turn(body, label=""))
    cue = "disjoint, time-matched"
    text = notice(history, goal)
    assert cue in text
    assert "population receiving the proposed action" in text
    assert cue not in notice(history + [dict(role="user", kind=PLAN_KIND, content=text)], goal)
    assert cue not in notice(list(turn("3 rows; showing 3.\n" + body, label="")), goal)
    assert cue not in notice(history, goal, model_calls=2)


@pytest.mark.parametrize("goal,expected", [
    ("Analyze the historical weekly sales trajectories across regions.", "recompute"),
    ("Compare historical usage patterns by segment.", "recompute"),
    ("分析历史数据中的客户变动。", "recompute"),
    ("用历史数据的走势预测销售额。", "recompute"),
    ("What did the historical report say about weekly sales trends?", "historical"),
    ("Show historical annual report trends.", "historical"),
    ("What did the previous report find about historical sales trends?", "historical"),
    ("上次报告在历史数据中发现的异常是什么？", "historical"),
    ("Compare the archived report with today's historical revenue series.", "compare"),
])
def test_archive_is_not_the_time_axis_in_the_selected_data(goal, expected):
    assert allowed_time_intents(goal) == {expected}


@pytest.mark.asyncio
@pytest.mark.parametrize("other,reason", [
    ("January {{net}} USD.", None),
    ("February {{net}} USD.", "period_mismatch"),
    ("January {{net}} CNY.", "unit_mismatch"),
    ("SKU AC48: {{net}} USD.", "identifier_mismatch"),
    ("{{net}}e3.", "placeholder_binding"),
    ("123{{net}}.", "placeholder_binding"),
    ("<!-- {{net}} -->", "placeholder_binding"),
])
async def test_reuse_same_line_keeps_each_claim_bound(other, reason):
    evidence, ref = monthly()
    text = "## Answer\nJanuary {{net}} USD. " + other
    if reason:
        with pytest.raises(AnalysisEvidenceError, match=reason):
            await bind_markdown(evidence, text, [ref])
    else:
        rendered = await bind_markdown(evidence, text, [ref])
        assert rendered.count("1753<!-- da-ref:") == 2
        assert rendered.count('"column":"net","row":0,"period":"2025-01"') == 2


def report_inputs():
    record = SimpleNamespace(columns=["period", "tier", "delay30_count", "delay60_count", "account_ids"],
                             series_numeric_columns=["delay30_count", "delay60_count"],
                             csv_ref="csv", row_count_capped=False)
    table = QueryTable("report", record, [["2025-03", "small", "2", "1", "CUS1234, CUS1235"],
                                         ["2025-03", "large", "1", "0", "CUS1288"]])
    reader = SimpleNamespace(task=SimpleNamespace(goal="Review delays."), table=AsyncMock(return_value=table),
                             valid_query_tables=AsyncMock(return_value=[table]), use_columns=Mock())
    ref = NumberReference(label="hits", query_ref="report", column="delay30_count", row=0, period="2025-03")
    return reader, ref, [{"label": "delays", "query_ref": "report", "columns": ["tier", "delay30_count"]}]


@pytest.mark.asyncio
async def test_named_fields_and_list_members_require_the_selected_projection_and_row():
    reader, ref, tables = report_inputs()
    header = chr(96) + "delay30_count" + chr(96)
    text = "## Answer\n" + header + " counts delayed accounts.\n{{delays}}\n{{hits}} accounts, including **CUS1234**."
    rendered = await bind_markdown(reader, text, [ref], tables=tables)
    assert header in rendered and "CUS1234" in rendered
    assert not reader.displayed_fields
    for replacement in ("CUS1288", "CUS12346", "CUS9999", "CUS1234%", "USD1234"):
        with pytest.raises(AnalysisEvidenceError):
            await bind_markdown(reader, text.replace("CUS1234", replacement), [ref], tables=tables)
    for wrong in ("delay60_count", "delay33_count", "delay30_count 993"):
        with pytest.raises(AnalysisEvidenceError):
            await bind_markdown(reader, text.replace("delay30_count", wrong), [ref], tables=tables)
    with pytest.raises(AnalysisEvidenceError):
        await bind_markdown(reader, "## Answer\n" + header + " shows delays.", [])


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["USD1234", "GBP1234", "CUS1234%", "$CUS1234"])
async def test_amounts_do_not_gain_support_by_matching_an_identifier(amount):
    reader, ref, _ = report_inputs()
    reader.table.return_value.rows[0][-1] = "USD1234, GBP1234, CUS1234"
    with pytest.raises(AnalysisEvidenceError):
        await bind_markdown(reader, "## Answer\n{{hits}} accounts. Value " + amount + ".", [ref])


@pytest.mark.asyncio
async def test_user_named_numeric_column_requires_connection_and_is_not_an_amount():
    reader, ref, _ = report_inputs()
    reader.task.goal = "Use churn_after_90d to review accounts."
    reader.connected_fields = AsyncMock(return_value=frozenset({"churn_after_90d", "churn_after_60d"}))
    body = "## Answer\n{{hits}} accounts. The input churn_after_90d is a 二元变量。"
    assert "churn_after_90d" in await bind_markdown(reader, body, [ref])
    for wrong in ["churn_after_60d", "churn_after_90d%", "\x60churn_after_90d\x60%", "churn_after_90d 90",
                  "churn_after_90days", "二元", "花费二元结果亏损"]:
        with pytest.raises(AnalysisEvidenceError):
            await bind_markdown(reader, body.replace("churn_after_90d", wrong), [ref])
    reader.connected_fields = AsyncMock(return_value=frozenset())
    with pytest.raises(AnalysisEvidenceError):
        await bind_markdown(reader, body, [ref])


@pytest.mark.asyncio
async def test_outcome_window_is_a_definition_only_if_the_user_specified_the_same_anchor_and_interval():
    reader, ref, _ = report_inputs()
    reader.task.goal = "规则为下单后 21 天内退货，请核对。"
    report = "## Answer\n{{hits}} cases. 口径为下单后21天内退货。"
    await bind_markdown(reader, report, [ref])
    await bind_markdown(reader, "## Answer\n{{hits}} cases. 下单后的 21 天是否已完整观测？", [ref])
    for wrong in ("下单后20天内", "下单前21天内", "发货后21天内", "下单后21天内增加21元",
                  "下单后21天内的平均耗时21天", "均值21天内", "下单后21天内9%"):
        with pytest.raises(AnalysisEvidenceError):
            await bind_markdown(reader, report.replace("下单后21天内", wrong), [ref])


@pytest.mark.asyncio
async def test_version_identifier_requires_the_requested_dataset_pin_and_never_excuses_amounts():
    reader, ref, _ = report_inputs()
    event = "evt_" + "a531" * 8
    reader.task.input_refs = ["dataset-version:" + event]
    quoted = chr(96) + event + chr(96)
    text = "## Answer\n{{hits}} cases. Version " + quoted
    await bind_markdown(reader, text, [ref])
    await bind_markdown(reader, text.replace(quoted, "dataset-version: " + event), [ref])
    for wrong in (quoted + "%", quoted + " 530", quoted.replace("a531", "a532"), event,
                  "dataset-version: " + event + "x", "dataset-version: " + event + " 元",
                  "dataset-version: " + event.replace("531", "683")):
        with pytest.raises(AnalysisEvidenceError):
            await bind_markdown(reader, text.replace(quoted, wrong), [ref])
    reader.task.input_refs = []
    with pytest.raises(AnalysisEvidenceError):
        await bind_markdown(reader, text, [ref])
