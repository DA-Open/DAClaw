from environments.benchmarks.harness_product.inputs import Case
from environments.benchmarks.harness_product.research_analysis import REPORT
from environments.benchmarks.harness_product.visual_export import short_query_refs
from harness.runtime.analysis_plan import AnalysisPlan


def test_delivery_rules_do_not_create_or_renumber_goals():
    for rules in (REPORT, REPORT.replace("- ", ""), "- Graph\n- Table\n- Summary"):
        case = Case("dacomp-da", "example", "Explain the pattern.", delivery_rules=rules)
        assert rules.strip() in case.message()
        plan = AnalysisPlan.draft(case.message(), ["analysis"])
        assert plan.goals == 1
        explicit = Case("dacomp-da", "example", "1. First?\n2. Second?", delivery_rules=rules)
        assert AnalysisPlan.draft(explicit.message(), ["analysis"]).goals == 2
        calls = [{"role": "assistant", "tool_calls": [{"id": "p", "name": "data.workflow_plan",
                  "args": {"objectives": ["baseline", "association", "implications"]}}]},
                 {"role": "tool", "name": "data.workflow_plan", "tool_call_id": "p"}]
        assert plan.with_workflow(calls).goals == 3
        calls[-1]["is_error"] = True
        assert plan.with_workflow(calls).goals == 1


def test_display_ids_only_shorten_verified_queries():
    key, other = "art_" + "1" * 32, "art_" + "2" * 32
    report = f"Source `{key}` {other} [file](artifact:{key})"
    text, lookup = short_query_refs(report, {key: {}})
    assert text == f"Source `Q01` {other} [file](artifact:{key})"
    assert lookup == {key: "Q01"}


def test_query_and_csv_links_share_one_verified_file(tmp_path):
    from hashlib import sha256

    import pytest

    from environments.benchmarks.harness_product.visual_export import localize_tables

    q, csv = "art_" + "a" * 32, "art_" + "b" * 32
    body = "category,value\nx,4\n"
    record = {"csv_ref": csv, "csv": body, "csv_sha256": sha256(body.encode()).hexdigest()}
    markdown = f"[evidence](artifact:{q}) [table](artifact://{csv})"
    assert localize_tables(markdown, {q: record}, tmp_path) == "[evidence](table_01.csv) [table](table_01.csv)"
    assert (tmp_path / "table_01.csv").read_bytes() == body.encode()
    with pytest.raises(ValueError, match="unverified"):
        localize_tables(markdown, {q: dict(record, csv="bad")}, tmp_path)
    with pytest.raises(ValueError, match="ambiguous"):
        localize_tables(markdown, {q: record, csv: dict(record, csv_ref=q)}, tmp_path)
