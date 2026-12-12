"""Synthetic compatibility checks for the data-expert display projection."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.data_agent.artifacts import ResultTable
from agent.data_agent.document import build_report_html
from agent.data_agent.viz import render_chart_html
from harness.dialogue import Dialogue
from harness.dialogue_presentation import (
    HIDDEN,
    analysis_text,
    projected_sample,
    projected_sql,
    redact_text,
    safe_generated_html,
)

_SAMPLE_VALUE = "demo-short"
_SAMPLE_HASH = "ab12" * 16


@pytest.mark.parametrize(("question", "answer", "evidence"), [
    ("Question", "Answer", "Evidence"),
    ("问题", "结论", "计算依据"),
])
def test_analysis_envelope_drops_protocol_and_preserves_statistics_and_markdown(question, answer, evidence):
    result = analysis_text(
        f"## {question}\n分析这个月\n\n## {answer}\n**销售额上升 12.5%**。"
        f"共 48 条<!-- da-ref: synthetic reference -->，哈希 {_SAMPLE_HASH}。\n"
        "* 保留 **Markdown** 和普通统计。\n"
        f"\n## {evidence}\n- art_{'b' * 32}\n"
    )
    assert "**销售额上升 12.5%**" in result
    assert "共 48 条" in result
    assert "* 保留 **Markdown** 和普通统计。" in result
    assert HIDDEN in result
    assert _SAMPLE_HASH not in result
    assert "分析这个月" not in result
    assert "da-ref:" not in result and "art_" not in result


def test_analysis_envelope_preserves_headings_in_a_fenced_excerpt():
    snippet = "```md\n## Evidence\n保留示例 Markdown。\n```"
    result = analysis_text(
        "## Question\n检查样式\n\n## Answer\n这是示例。\n\n"
        f"{snippet}\n\n实际覆盖 40 行。\n\n## Evidence\n- art_{'b' * 32}"
    )
    assert snippet in result
    assert "实际覆盖 40 行" in result
    assert "art_" not in result


@pytest.mark.parametrize("table", [
    "地区 | api_key | 数量\n--- | --- | ---\n华东 | {value} | 48\n",
    "| 地区 | api_key | 数量 |\n| --- | --- | --- |\n| A\\|B | {value} | 48 |\n",
])
def test_markdown_table_hides_short_credential_and_keeps_the_other_cells(table):
    result = analysis_text("## Answer\n" + table.format(value=_SAMPLE_VALUE))
    assert _SAMPLE_VALUE not in result
    assert HIDDEN in result
    assert "48" in result
    if "A\\|B" in table:
        assert "A\\|B" in result


def test_prefixed_credential_labels_do_not_confuse_metric_labels():
    numeric_total = "12345678901234567890123456789012"
    source = (
        f"db_password: {_SAMPLE_VALUE}。service_account_secret: {_SAMPLE_VALUE}\n"
        f"token_count: 48；流水累计 {numeric_total}。"
    )
    result = redact_text(source)
    assert _SAMPLE_VALUE not in result
    assert "token_count: 48" in result
    assert numeric_total in result


def test_redaction_keeps_a_structured_response_valid_json():
    source = json.dumps({"api_key": _SAMPLE_VALUE, "token_count": 48})
    assert json.loads(analysis_text(source)) == {"api_key": HIDDEN, "token_count": 48}


def test_sample_projection_hides_an_already_truncated_credential_cell():
    source = {
        "columns": [{"name": "session_token", "type": "VARCHAR"}, "checksum_count", "hash", "sales"],
        "column_count": 4,
        "rows": [["a" * 64, "48", _SAMPLE_HASH, 12.5], [None, "0", "", 7]],
        "row_count": 2,
        "revision": 9,
    }
    rendered = projected_sample(source)
    assert rendered["rows"] == [[HIDDEN, "48", HIDDEN, 12.5], [None, "0", "", 7]]
    assert rendered["revision"] == 9 and rendered["row_count"] == 2
    assert rendered["column_count"] == 4
    assert projected_sql("SELECT SUM(sales), COUNT(checksum_count) FROM stats") == (
        "SELECT SUM(sales), COUNT(checksum_count) FROM stats"
    )
    assert projected_sql(f"SELECT sales FROM stats WHERE session_token = '{_SAMPLE_VALUE}'") == HIDDEN


@pytest.fixture
def chart_result():
    return ResultTable(
        artifact_id="synthetic-result",
        kind="sql_result",
        columns=[{"name": "month", "type": "VARCHAR"}, {"name": "token_count", "type": "BIGINT"}],
        rows=[["2026-01", 12], ["2026-02", 48]],
        row_count=2,
    )


def test_verified_renderer_output_for_normal_metrics_remains_viewable(chart_result):
    chart = render_chart_html(chart_result, chart_type="bar", provenance="SELECT month, token_count FROM stats")
    assert "ch.setOption(" in chart
    assert safe_generated_html(chart)


def test_chart_options_with_hash_shaped_classification_values_are_not_viewable(chart_result):
    chart_result.rows[0][0] = _SAMPLE_HASH
    html = render_chart_html(chart_result, chart_type="bar", provenance="SELECT * FROM stats")
    assert "ch.setOption(" in html
    assert _SAMPLE_HASH in html
    assert not safe_generated_html(html)


@pytest.mark.asyncio
@pytest.mark.parametrize("nested_chart", [False, True])
@pytest.mark.parametrize(("field", "permitted"), [("item", True), ("api_key", False)])
async def test_verified_renderer_checks_query_columns_omitted_by_the_chart_template(nested_chart, field, permitted):
    task = SimpleNamespace(id="synthetic-task")
    actor = SimpleNamespace(scope_id="synthetic-scope")
    query = json.dumps({"columns": [field, "token_count"], "sql": "SELECT * FROM stats"}).encode()
    metadata = {
        "art_query": SimpleNamespace(task_id=task.id, name="query/fixture", media_type="application/json",
                                     size_bytes=len(query)),
        "art_chart": SimpleNamespace(task_id=task.id, name="chart/fixture", media_type="text/html",
                                     source_refs=["art_query"]),
    }
    service = SimpleNamespace(
        repos=SimpleNamespace(artifacts=SimpleNamespace(get=AsyncMock(side_effect=lambda _, ref: metadata[ref]))),
        delivery=SimpleNamespace(artifacts=SimpleNamespace(read=AsyncMock(
            return_value=SimpleNamespace(content=query)))),
    )
    rendered = SimpleNamespace(source_refs=["art_chart" if nested_chart else "art_query"])
    assert await Dialogue.safe_renderer_inputs(service, actor, task, rendered) is permitted


def test_report_markdown_and_highlighted_sql_hide_short_credential_values(chart_result):
    section = {"type": "chart", "result": chart_result, "chart_type": "bar"}
    report = build_report_html(
        "Synthetic metrics",
        [section, {"type": "narrative", "text": f"db_password: `{_SAMPLE_VALUE}`"}],
    )
    assert not safe_generated_html(report)
    chart = render_chart_html(
        chart_result,
        chart_type="bar",
        provenance=f"SELECT token_count FROM stats WHERE api_key = '{_SAMPLE_VALUE}'",
    )
    assert not safe_generated_html(chart)
