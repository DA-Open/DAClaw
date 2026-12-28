"""Compile a small deterministic SQL DAG using the locked DuckDB parser."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import math
import re

import duckdb

from ..personal.transform_types import ENGINE, NAME, TransformArguments, TransformModel, key

_LAYER = {"stg": 0, "int": 1, "fct": 2}
# Deliberate SQL subset. Time and random values must enter through pinned parameters.
_FUNCTIONS = frozenset("""
    abs approx_count_distinct avg btrim ceil ceiling char_length concat concat_ws count count_star date_diff
    dara_label_key date_part date_trunc datediff day dayofmonth dense_rank ends_with epoch extract first floor
    greatest lag last lead least left length listagg lower lpad ltrim max md5 median min month
    nullif rank regexp_extract regexp_full_match regexp_matches regexp_replace replace right
    round row_number rpad rtrim sha256 split_part starts_with stddev_pop stddev_samp strftime
    string_agg strpos substr substring sum trim try_strptime upper variance var_pop var_samp year
    + - * / // % ^ || ~ & |
""".split())
# The DuckDB parser adds the main schema to these built-in SQL forms.
_PARSER_QUALIFIED_FUNCTIONS = frozenset({"trim", "substring"})
_DYNAMIC_NAMES = frozenset("""
    current_catalog current_date current_role current_schema current_time current_timestamp
    current_user localtime localtimestamp session_user transaction_timestamp user
""".split())
_TABLES = frozenset({"BASE_TABLE", "TABLE_FUNCTION", "JOIN", "SUBQUERY", "EXPRESSION_LIST",
                     "EMPTY", "CTE", "PIVOT"})


@dataclass(frozen=True)
class CompiledModel:
    definition: TransformModel
    query: str
    upstream: tuple[str, ...]


@dataclass(frozen=True)
class CompiledPipeline:
    version: str
    models: list[CompiledModel]


def _name(s):
    return isinstance(s, str) and re.fullmatch(NAME, s) is not None


def compile_pipeline(con, spec: TransformArguments) -> CompiledPipeline:
    if not all(_name(name) for name in spec.sources):
        raise ValueError("source aliases must be short lowercase SQL identifiers")
    models = {model.name: model for model in spec.models}
    if len(models) != len(spec.models) or spec.output_model not in models:
        raise ValueError("model names must be unique and include output_model")
    queries, refs, direct_sources = {}, {}, {}
    for model in spec.models:
        queries[model.name], refs[model.name], direct_sources[model.name] = _compile(con, model, spec.sources, models)
    parents = {name: tuple([f"source:{s}" for s in sorted(direct_sources[name])]
                           + [f"model:{r}" for r in sorted(refs[name])]) for name in models}
    pending = {name: len(deps) for name, deps in refs.items()}
    ready = deque(name for name in models if pending[name] == 0)
    order = []
    while ready:
        name = ready.popleft()
        order.append(name)
        for dependent, deps in refs.items():
            if name in deps:
                pending[dependent] -= 1
                if pending[dependent] == 0:
                    ready.append(dependent)
    if len(order) != len(models):
        raise ValueError("pipeline has a cycle in ref() dependencies")
    upstream = {model: set(refs[model]) for model in models}
    for name in order:
        for ref in refs[name]:
            if _LAYER[models[ref].layer] > _LAYER[models[name].layer]:
                raise ValueError(f"model {name} depends on a later layer")
            upstream[name].update(upstream[ref])
            direct_sources[name].update(direct_sources[ref])
        if not direct_sources[name]:
            raise ValueError(f"model {name} does not depend on a registered source")
    output = spec.output_model
    if len(upstream[output]) != len(models) - 1 or direct_sources[output] != set(spec.sources):
        raise ValueError("output_model must use all supplied models and sources")
    version = key([ENGINE, spec.model_dump(mode="json")])
    return CompiledPipeline(version, [CompiledModel(models[name], queries[name], parents[name]) for name in order])


def _compile(con, model, sources, models):
    try:
        statements = con.extract_statements(model.sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise ValueError("use exactly one read-only SELECT or WITH query per model")
        tree = json.loads(con.execute("SELECT json_serialize_sql(?)", [model.sql]).fetchone()[0])
        if tree.get("error"):
            raise ValueError("the SQL parser could not serialize this SELECT")
    except (duckdb.Error, RecursionError) as exc:
        raise ValueError(f"SQL could not be parsed: {exc}") from exc
    statement, = tree["statements"]
    parameters = {entry["key"] for entry in statement["named_param_map"]}
    if parameters != set(model.parameters) or not all(_name(name) for name in parameters):
        raise ValueError("every named SQL parameter must have exactly one supplied value")
    if not all(not isinstance(value, float) or math.isfinite(value) for value in model.parameters.values()):
        raise ValueError("SQL parameters must be finite values")
    dependencies, used_sources = set(), set()

    def relation(node, ctes):
        kind = node["type"]
        if kind not in _TABLES or node.get("sample"):
            raise ValueError("only registered sources, model references and local CTEs may be read")
        if kind == "BASE_TABLE":
            if (node.get("catalog_name") or node.get("schema_name") or node.get("at_clause")
                    or node["table_name"].lower() not in ctes):
                raise ValueError("use source('alias') or ref('model') for a table")
        if kind == "TABLE_FUNCTION":
            fn = node["function"]
            fields = [_literal(child) for child in fn["children"]]
            name = fields[-1] if fields else ""
            if fn["function_name"] == "source" and len(fields) in (1, 2) and name in sources:
                used_sources.add(name)
                table = f"_de_src_{name}"
            elif fn["function_name"] == "ref" and len(fields) == 1 and name in models:
                dependencies.add(name)
                table = f"_de_model_{name}"
            else:
                raise ValueError("unknown source() or ref(); use a declared literal name")
            alias = node["alias"] or name
            aliases = node["column_name_alias"]
            offset = node["query_location"]
            node.clear()
            node.update(type="BASE_TABLE", alias=alias, sample=None, query_location=offset, schema_name="",
                        table_name=table, column_name_alias=aliases, catalog_name="", at_clause=None)

    def visit(node, ctes=frozenset()):
        if isinstance(node, list):
            for value in node:
                visit(value, ctes)
            return
        if not isinstance(node, dict):
            return
        kind = node.get("type")
        if not isinstance(kind, str):
            kind = None
        if kind in _TABLES and "query_location" in node and not node.get("class"):
            relation(node, ctes)
        if node.get("cte_map"):
            names = {entry["key"].lower() for entry in node["cte_map"]["map"]}
            if any(name.startswith("_de_") for name in names):
                raise ValueError("CTEs cannot use the internal table prefix")
            ctes = ctes | names
        if node.get("class") == "COLUMN_REF" and len(node["column_names"]) == 1:
            if node["column_names"][0].lower() in _DYNAMIC_NAMES:
                raise ValueError("runtime-dependent SQL values must be fixed parameters")
        if kind in ("FUNCTION", "WINDOW_AGGREGATE"):
            function = node.get("function_name")
            schema = node.get("schema")
            allowed_schema = not schema or (schema == "main" and function in _PARSER_QUALIFIED_FUNCTIONS)
            if function not in _FUNCTIONS or not allowed_schema or node.get("catalog"):
                name = f" {function!r}" if _name(function) else ""
                raise ValueError(
                    f"unsupported SQL function{name} in model {model.name}; "
                    "use a supported deterministic function without a schema or a fixed parameter"
                )
        if kind in {"SAMPLE_MODIFIER", "RECURSIVE_CTE_NODE", "PIVOT"} or node.get("sample"):
            raise ValueError("runtime sampling, pivot and recursive CTEs are not part of a transformation")
        # The table parser can introduce new relation kinds independently of expression kinds.
        for field, value in node.items():
            if field in {"from_table", "left", "right", "source"} and isinstance(value, dict) and "alias" in value \
                    and "sample" in value and "class" not in value and value["type"] not in _TABLES:
                raise ValueError("unsupported SQL relation")
            visit(value, ctes)

    try:
        visit(statement)
        sql = con.execute("SELECT json_deserialize_sql(?)", [json.dumps(tree)]).fetchone()[0]
    except (duckdb.Error, KeyError, RecursionError) as exc:
        raise ValueError(f"unsupported SQL structure in model {model.name}: {exc}") from exc
    return sql, dependencies, used_sources


def _literal(node):
    value = node.get("value")
    if node.get("class") != "CONSTANT" or not isinstance(value, dict) or value.get("is_null"):
        raise ValueError("use a literal name in source() and ref()")
    name = value.get("value")
    if not _name(name):
        raise ValueError("use a literal name in source() and ref()")
    return name
