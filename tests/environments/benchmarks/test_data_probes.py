from io import BytesIO
import json
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pyarrow.parquet as parquet
import pytest

from environments.benchmarks.harness_product import data_probes, native_data, native_data_components as components


def test_public_data_projections_preserve_keys_text_and_all_aliases():
    table = data_probes._csv_table(b'id,metric,value\n001,workers,17.00\n002,workers,\n')
    expected = [{"id": "001", "metric": "workers", "value": "17.00"},
                {"id": "002", "metric": "workers", "value": ""}]
    assert parquet.read_table(BytesIO(data_probes._parquet(table))).to_pylist() == expected
    aliases = data_probes._aliases(json.dumps({"company_items": {"甲": ["a", "a2"]}}).encode())
    assert aliases.to_pylist() == [{"kind": "company_items", "chinese": "甲", "english": "a"},
                                  {"kind": "company_items", "chinese": "甲", "english": "a2"}]


def test_indicator_catalog_groups_all_labels_without_entity_values():
    table = data_probes._csv_table(b"bmCode,secondTargetNum,targetName,targetUnit,value\n"
                                   b"A,12,employees,people,7277\nB,12,staff,people,2989\n"
                                   b"C,12,staff,people,100\n")
    catalog = data_probes._indicator_catalog(table).to_pylist()
    assert catalog == [{"secondTargetNum": "12", "targetName": "employees", "targetUnit": "people",
                        "targetName_count": 1},
                       {"secondTargetNum": "12", "targetName": "staff", "targetUnit": "people",
                        "targetName_count": 2}]


@pytest.mark.asyncio
async def test_verified_table_capture_uses_cited_query_not_later_matching_schema():
    def respond(request):
        if request.url.path == "/artifacts/cited":
            return httpx.Response(200, json={"csv_ref": "table", "row_count_capped": False, "row_count": 1})
        assert request.url.path == "/artifacts/table"
        return httpx.Response(200, text="category,value\nA,4\n")

    steps = [{"tool": "data.query", "status": "succeeded", "result": {
        "data": {"columns": ["category", "value"], "query_ref": ref}}} for ref in ("cited", "later")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://test.invalid") as api:
        captured = await native_data._query_component(api, steps, ("category", "value"), {"cited"})
    assert captured["query_ref"] == "cited" and captured["cited_in_verified_reply"]


def test_model_bird_context_contains_ddl_and_ambiguous_query_only(tmp_path):
    public = tmp_path / "hf"
    folder = public / "toy"
    folder.mkdir(parents=True)
    dataset = {"instance_id": "toy_1", "category": "Query", "selected_database": "toy",
               "amb_user_query": "Compare the most effective sites.", "query": "hidden intent",
               "sol_sql": "hidden SQL", "user_query_ambiguity": "hidden annotation"}
    (public / "bird_interact_data.jsonl").write_text(json.dumps(dataset) + "\n", encoding="utf-8")
    (folder / "toy_schema.txt").write_text('CREATE TABLE "sites" (\n  score numeric\n);\n\n'
                                          'First 3 rows:\nprivate example value\n', encoding="utf-8")
    case = data_probes._bird(tmp_path, "toy_1")
    assert not case.blockers and case.inputs["ddl_tables"] == 1
    assert 'CREATE TABLE "sites"' in case.message and dataset["amb_user_query"] in case.message
    assert "hidden" not in case.message and "private example value" not in case.message


def test_spider_recovers_schema_from_local_zip_prefix_and_checks_sql_without_rows(tmp_path):
    relative = "spider2-lite/resource/databases/sqlite/toy/DDL.csv"
    full = BytesIO()
    body = b'table_name,DDL\nsites,"CREATE TABLE sites (\nindex INTEGER,\nid INTEGER,\nscore REAL);"\n'
    with ZipFile(full, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("Spider2-main/" + relative, body)
    prefix = full.getvalue().rpartition(b"PK\x01\x02")[0]
    (tmp_path / "source.zip.part").write_bytes(prefix)
    row = {"instance_id": "local001", "db": "toy", "question": "Which site has the highest score?"}
    (tmp_path / "spider2-lite.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert components._zip_member(tmp_path, relative) == body
    output = components._grade_spider(tmp_path, "local001", "SELECT id FROM sites ORDER BY score DESC LIMIT 1")
    assert output == {"compiled": True, "database_rows_used": False, "official_scored": False}
    assert not components._grade_spider(tmp_path, "local001", "SELECT wrong_column FROM sites")["compiled"]
    assert not components._grade_spider(tmp_path, "local001", "DELETE FROM sites")["compiled"]


def test_restricted_scalar_conversion_keeps_the_guard_and_type():
    import numpy as np

    snippet = ("import numpy as np\ndef task_func(x):\n"
               "    return x.item() if isinstance(x, np.generic) else x")
    convert = components._restricted_func(snippet)
    assert type(convert(np.int64(7))) is int
    assert convert(1.5) == 1.5
    for bad in ("x.item()", "x.item(1) if isinstance(x, np.generic) else x",
                "x.item() if isinstance(other, np.generic) else x", "np.generic"):
        with pytest.raises(ValueError):
            components._restricted_func("def task_func(x):\n    return " + bad)


def test_restricted_code_supports_the_task_without_file_or_unapproved_imports():
    snippet = ("from collections import Counter\n"
               "def task_func(items):\n"
               "    return sum(value for value, _ in items), dict(Counter(cat for _, cat in items))\n")
    func = components._restricted_func(snippet)
    assert func([(3, "a"), (5, "a"), (-1, "b")]) == (7, {"a": 2, "b": 1})
    for code in ('def task_func(items):\n    return open("unknown")',
                 'import os\ndef task_func(items):\n    return items',
                 'def task_func(items):\n    return items.__class__'):
        with pytest.raises(ValueError):
            components._restricted_func(code)
