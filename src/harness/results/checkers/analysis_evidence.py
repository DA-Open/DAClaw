"""Recover versioned CSV evidence from this task's authorized tool receipts."""
from __future__ import annotations

import csv
import io
import json
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import cached_property
from pathlib import Path

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from ...contracts import Action, Actor, HarnessError, MemoryRecord, NotFound, Task, TaskStatus, ToolResult, canonical_hash
from ...interfaces import ArtifactStore
from ...storage.repositories import ArtifactRepository, Repositories
from . import successful_tool_results


_JSON_OBJECT = TypeAdapter(dict)
ARCHIVE_QUERY_ERRORS = (HarnessError, OSError, ValueError, csv.Error, KeyError)
CSV_OUTPUT_PREFIX = "CSV output schema: "
CSV_SELECTION_ERROR = "CSV output requires exactly one final result query as evidence"
CSV_FULL_ERROR = "CSV output requires a completed full_csv=true query"


# A direct file export command is enough. Reading a CSV or mentioning a filename
# elsewhere in the request does not make a query preview a deliverable.
_CSV_COMMAND = re.compile(
    r"(?:^|[.!?;:]\s+|\n)\s*(?:please\s+)?(?:save|export|write)\s+"
    r"(?:(?:(?:the|your)\s+)?(?:(?:final|complete)\s+)?(?:results?|output|table|dataframe)\s+(?:as|to|into)\s+)?"
    r"(?:['\x60\"])?[\w.-]+\.csv(?=[\s,;:!?'\"\x60]|\.(?:\s|$)|$)",
    re.I,
)


def requires_full_csv(goal: str) -> bool:
    """Honor explicit query flags and direct requests to save a CSV file."""
    return bool(re.search(r"\bfull_csv\s*=\s*true\b", goal, re.I) or _CSV_COMMAND.search(goal))


class AnalysisEvidenceError(ValueError):
    """The output cannot be supported by the task's durable evidence."""


class CsvStackInput(BaseModel, extra="forbid"):
    table: str = Field(min_length=1, max_length=128)
    label: str | None = Field(default=None, min_length=1, max_length=160)
    fields: dict[str, str | None] = Field(max_length=128)
    scale: dict[str, Decimal] = Field(default_factory=dict, max_length=128)


class CsvStackSchema(BaseModel, extra="forbid"):
    source_column: str | None = Field(default=None, min_length=1, max_length=128)
    inputs: list[CsvStackInput] = Field(min_length=2, max_length=12)
    distinct: bool | None = None


def _public_csv_schema(question: str, start: int = 0) -> CsvOutputSchema | None:
    """Project only an explicit ordered, quoted output list from the public instructions."""
    name = r'"([^"\r\n]+)"'
    sequence = r'(?:"[^"\r\n]+"(?:\s*,\s*(?:and\s+)?|\s+and\s+))*"[^"\r\n]+"'
    match = re.search(r"\b(?:containing|with) (?:the )?(?:following )?columns\s*:?\s*(" + sequence + ")",
                      question[start:], flags=re.IGNORECASE)
    if not match or re.search(r"[.?!;](?:\s|$)", question[start:start + match.start()]):
        return None
    suffix = question[start + match.end():].lstrip()
    if (re.match(r"and\b", suffix, flags=re.IGNORECASE)
            or (suffix.startswith(",") and not re.match(r"\s*(?:where|which)\b", suffix[1:], flags=re.IGNORECASE))):
        return None  # Do not enforce a partial list when public names mix formats.
    columns = re.findall(name, match[1])
    if len(columns) > 128 or len(set(columns)) != len(columns) or not all(column.strip() for column in columns):
        return None
    nonempty = [column for column in columns if re.search(
        r"\bcalculate (?:the )?" + re.escape(column) + r" for each\b", question, flags=re.IGNORECASE)]
    return CsvOutputSchema(columns=columns, nonempty=nonempty)


class CsvOutputSchema(BaseModel, extra="forbid"):
    columns: list[str] = Field(min_length=1, max_length=128)
    nonempty: list[str] = Field(default_factory=list, max_length=128)
    stack: CsvStackSchema | None = None

    @classmethod
    def from_goal(cls, goal: str) -> CsvOutputSchema | None:
        requested = [line.removeprefix(CSV_OUTPUT_PREFIX) for line in goal.splitlines()
                     if line.startswith(CSV_OUTPUT_PREFIX)]
        if not requested:
            command = _CSV_COMMAND.search(goal)
            return _public_csv_schema(goal, command.end()) if command else None
        if len(requested) != 1:
            raise AnalysisEvidenceError("CSV output requires one explicit schema")
        try:
            spec = cls.model_validate_json(requested[0])
        except ValidationError as error:
            raise AnalysisEvidenceError("CSV output schema has an invalid columns, nonempty, or stack declaration") from error
        if (any(not name.strip() for name in spec.columns) or len(set(spec.columns)) != len(spec.columns)
                or not set(spec.nonempty).issubset(spec.columns)):
            raise AnalysisEvidenceError("CSV output columns must be unique; nonempty columns must be listed in columns")
        if spec.stack is not None and spec.stack.source_column is None:
            raise AnalysisEvidenceError("explicit CSV stack requires a source column")
        spec.validate_stack()
        return spec

    def validate_stack(self) -> None:
        if self.stack is None:
            return
        source = self.stack.source_column
        if ((source is not None and source not in self.columns)
                or len({item.table.casefold() for item in self.stack.inputs}) != len(self.stack.inputs)):
            raise AnalysisEvidenceError("CSV stack needs distinct input table aliases and any source column must be in the output")
        projected = set(self.columns) - {source}
        for item in self.stack.inputs:
            if (set(item.fields) != projected or any(name is not None and not name.strip() for name in item.fields.values())
                    or any(item.fields.get(name) is None or not factor.is_finite() or not 0 < factor <= 10**12
                           or factor.adjusted() < -12 or len(factor.as_tuple().digits) > 24
                           for name, factor in item.scale.items())):
                raise AnalysisEvidenceError("CSV stack must map every output field to a source column or null and declare valid positive scales")

    def stack_digest(self) -> str:
        return canonical_hash(self.model_dump(mode="json", exclude_none=True))

    def verify(self, table: QueryTable) -> None:
        if table.record.row_count_capped:
            raise AnalysisEvidenceError("CSV output is capped; produce a complete result query")
        if table.columns != self.columns:
            raise AnalysisEvidenceError(f"CSV output columns must be {self.columns!r} in that order; got {table.columns!r}")
        if self.stack is not None:
            review = table.record.stack_review or {}
            if review.get("contract") != self.stack_digest() or review.get("status") != "matched":
                raise AnalysisEvidenceError("CSV stack could not be verified against the locked inputs and declared mappings. "
                                            "Preserve source rows, duplicates and nulls, and apply only the declared unit scales.")
        for name in self.nonempty:
            index = table.columns.index(name)
            first_blank = next((i + 1 for i, row in enumerate(table.rows) if not row[index].strip()), None)
            if first_blank is not None:
                raise AnalysisEvidenceError(f"CSV output column {name!r} is blank at data row {first_blank}; use verified source data")


class NumberReference(BaseModel, extra="forbid"):
    label: str = Field(pattern=r"^[a-zA-Z_][a-zA-Z_0-9]*$", max_length=80)
    query_ref: str = Field(min_length=1)
    column: str = Field(min_length=1)
    row: int = Field(ge=0, strict=True)
    period: str = Field(min_length=1)


class _QueryRecord(BaseModel):
    sql: str
    columns: list[str]
    row_count: int = Field(ge=0)
    row_count_capped: bool
    full_csv: bool = Field(default=False, strict=True)
    csv_ref: str
    source_versions: dict[str, str]
    series_numeric_columns: list[str]
    join_grain: dict | None = None
    stack_review: dict | None = None


@dataclass(frozen=True)
class QueryTable:
    ref: str
    record: _QueryRecord
    rows: list[list[str]]

    @property
    def columns(self) -> list[str]:
        return self.record.columns

    @cached_property
    def _select(self) -> dict:
        """Parse the locked SQL once per query, without executing author-supplied SQL."""
        import duckdb

        sql = getattr(self.record, "sql", "")
        if not sql:
            return {}
        try:
            with duckdb.connect(":memory:", config={"threads": 1, "enable_external_access": False}) as con:
                result = con.execute("SELECT json_serialize_sql(?, skip_null := true)", [sql]).fetchone()
            statement, = json.loads(result[0])["statements"]
            return statement["node"]
        except (duckdb.Error, KeyError, TypeError, ValueError, RecursionError):
            return {}

    @cached_property
    def projections(self) -> dict[str, dict]:
        try:
            node = self._select
            fields = node["select_list"]
            if len(fields) != len(self.columns):
                return {}
            return self._resolve(dict(zip(self.columns, fields, strict=True)))
        except (KeyError, TypeError, ValueError, RecursionError):
            return {}

    def input_expression(self, field: dict) -> dict:
        """Follow one aggregate argument through direct, unambiguous inputs."""
        if field.get("class") != "COLUMN_REF":
            return field
        return self._resolve({"": field}, strict=True).get("", {})

    def _resolve(self, projections: dict[str, dict], *, strict: bool = False) -> dict[str, dict]:
        node = self._select
        try:
            # Resolve transparent projections through a single named CTE or subquery.
            # Never guess lineage through joins, positional aliases or ambiguous names.
            ctes = {item["key"]: item["value"]["query"]["node"]
                    for item in node.get("cte_map", {}).get("map", [])
                    if not item["value"].get("aliases")}
            for _ in range(len(ctes) + 1):
                source = node.get("from_table", {})
                if source.get("column_name_alias") or (strict and (source.get("schema_name") or source.get("catalog_name"))):
                    break
                if source.get("type") == "SUBQUERY":
                    node = source["subquery"]["node"]
                elif source.get("type") == "BASE_TABLE" and source.get("table_name") in ctes:
                    node = ctes.pop(source["table_name"])
                else:
                    break
                aliases = {}
                fields = node.get("select_list", [])
                stars = [f for f in fields if f.get("class") == "STAR"]
                if strict and (node.get("cte_map", {}).get("map") or len(stars) > 1 or
                               any(f.get(key) for f in stars for key in
                                   ("replace_list", "rename_list", "exclude_list", "qualified_exclude_list", "columns"))):
                    break
                for field in fields:
                    alias = field.get("alias") or (field.get("column_names") or [""])[-1]
                    aliases[alias] = field if alias not in aliases else None
                for column, field in projections.items():
                    if field["class"] == "COLUMN_REF":
                        name = field["column_names"][-1]
                        if strict and ((name not in aliases and not stars) or
                                       (name in aliases and aliases[name] is None)):
                            return {}
                        projections[column] = aliases.get(name) or field
            return projections
        except (KeyError, TypeError, ValueError, RecursionError):
            return {}

    @cached_property
    def grouped_bands(self) -> bool:
        return self._verified_bands()

    @cached_property
    def keyed_bands(self) -> bool:
        """Repeated bands are eligible only as part of a complete, paired projection."""
        keys = [i for i, name in enumerate(self.columns)
                if name != "period" and name not in self.record.series_numeric_columns]
        return len(keys) == 1 and self._verified_bands(keys[0])

    def _verified_bands(self, key: int | None = None) -> bool:
        """Require direct grouped source columns, never amounts or generated labels."""
        if (self.columns.count("period") != 1 or getattr(self.record, "row_count_capped", True)
                or len(self.rows) < 3 or self.record.row_count != len(self.rows)):
            return False
        pos = self.columns.index("period")
        labels = {row[pos] for row in self.rows}
        repeated = len(labels) < len(self.rows)
        if len(labels) < 3 or repeated != (key is not None):
            return False
        spans = []
        for label in labels:
            if left := re.fullmatch(r"<(\d{1,9})", label):
                spans.append((-1, int(left[1])))
            elif mid := re.fullmatch(r"(\d{1,9})[-–](\d{1,9})", label):
                spans.append((int(mid[1]), int(mid[2])))
            elif right := re.fullmatch(r"(\d{1,9})\+", label):
                spans.append((int(right[1]), 10**9))
            else:
                return False
        spans.sort()
        if (spans[0][0] != -1 or spans[-1][1] != 10**9 or any(lo >= hi for lo, hi in spans)
                or any(c - b not in (0, 1) for (_, b), (c, _) in zip(spans, spans[1:]))):
            return False

        # Check the locked query, not a model-authored header or a list of constants.
        node = self._select
        groups = node.get("group_expressions", [])
        fields = node.get("select_list", [])
        positions = [pos] if key is None else [pos, key]
        if (len(groups) != len(positions) or len(fields) != len(self.columns)
                or any(fields[i].get("class") != "COLUMN_REF" for i in positions)):
            return False
        source = node.get("from_table", {})
        if key is not None and (source.get("column_name_alias") or node.get("group_sets") != [[0, 1]]):
            return False
        if ctes := node.get("cte_map", {}).get("map"):
            # The band must still be a direct source column. A numeric cast on
            # a different measure cannot generate a literal interval label.
            if (len(ctes) != 1 or source.get("type") != "BASE_TABLE"
                    or source.get("table_name") != ctes[0]["key"]):
                return False
            inner = ctes[0]["value"]["query"]["node"]
            if inner.get("type") != "SELECT_NODE" or inner.get("cte_map", {}).get("map"):
                return False
            items = inner.get("select_list", [])
            if key is not None or any(item.get("class") == "CAST" for item in items):
                # Positional renames, stars or duplicate aliases obscure which expression is grouped.
                if ctes[0]["value"].get("aliases") or source.get("column_name_alias"):
                    return False
                named = {}
                for item in items:
                    name = (item.get("alias") or (item.get("column_names") or [""])[-1]).casefold()
                    if not name or name in named:
                        return False
                    named[name] = item.get("class")
                    if named[name] != "COLUMN_REF" and not (
                        named[name] == "CAST" and item.get("child", {}).get("class") == "COLUMN_REF"
                        and item.get("cast_type", {}).get("id") in {"DOUBLE", "FLOAT", "DECIMAL", "INTEGER", "BIGINT"}
                    ):
                        return False
                if any(named.get(fields[i]["column_names"][-1].casefold()) != "COLUMN_REF" for i in positions):
                    return False
            elif any(item.get("class") not in {"COLUMN_REF", "STAR"} or item.get("replace_list")
                     or item.get("columns") for item in items):
                return False
            source = inner.get("from_table", {})
        pending = [source]
        while pending:
            table = pending.pop()
            if table.get("type") == "JOIN":
                pending.extend((table.get("left", {}), table.get("right", {})))
            elif table.get("type") != "BASE_TABLE":
                return False
        return all(any((group.get("class") == "COLUMN_REF" and
                        group.get("column_names") == fields[i]["column_names"])
                       or (group.get("class") == "CONSTANT" and group.get("value", {}).get("value") == i + 1)
                       for group in groups) for i in positions)

    def number(self, reference: NumberReference) -> str:
        if reference.row >= len(self.rows):
            raise AnalysisEvidenceError("[invalid_reference] [reference_row] Choose an existing zero-based data row.")
        if reference.column not in self.record.series_numeric_columns or self.columns.count(reference.column) != 1:
            raise AnalysisEvidenceError("[invalid_reference] [reference_column] Choose a unique numeric output column.")
        if self.columns.count("period") != 1:
            raise AnalysisEvidenceError("[invalid_reference] [reference_period_column] Use a query with one period column.")
        row = self.rows[reference.row]
        if row[self.columns.index("period")] != reference.period:
            raise AnalysisEvidenceError("[period_mismatch] [reference_period] Use the selected row's exact period.")
        value = row[self.columns.index(reference.column)]
        decimal(value)
        return value


def decimal(value: str) -> Decimal:
    try:
        number = Decimal(value.replace(",", "").replace("−", "-"))
    except InvalidOperation:
        raise AnalysisEvidenceError("[invalid_reference] [non_numeric_cell] Refer to a finite numeric cell.") from None
    if not number.is_finite():
        raise AnalysisEvidenceError("[invalid_reference] [non_numeric_cell] Refer to a finite numeric cell.")
    return number


class AnalysisEvidence:
    def __init__(self, task: Task, artifacts: ArtifactStore, records: ArtifactRepository, actions: Sequence[Action]):
        self.task = task
        self.artifacts = artifacts
        self.records = records
        self.actions = actions
        self.actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        self._receipts: dict[str, dict[str, tuple[Action, ToolResult]]] = {}
        self._tables: dict[str, QueryTable] = {}
        self._used_columns: dict[str, set[str]] = defaultdict(set)
        self._locks: dict[str, set[str]] | None = None
        self._source_aliases: dict[str, set[str]] = defaultdict(set)

    @classmethod
    async def for_archive(cls, repos: Repositories, artifacts: ArtifactStore, record: MemoryRecord) -> AnalysisEvidence:
        """Construct a reader for the original task without resolving current data versions."""
        task = await repos.tasks.get(record.scope_id, record.source_ref.removeprefix("task:"))
        if task.status is not TaskStatus.SUCCEEDED:
            raise AnalysisEvidenceError("the archived task is not a completed analysis")
        return cls(task, artifacts, repos.artifacts, await repos.actions.list_for_task(task.id))

    async def receipts(self, tool: str) -> dict[str, tuple[Action, ToolResult]]:
        if tool not in self._receipts:
            receipts = await successful_tool_results(self.actions, self.artifacts, self.actor, self.task.id, tool)
            refs = {}
            for action, result in receipts:
                ref = (result.data or {}).get({"data.query": "query_ref", "charts.render": "chart_ref",
                                              "reports.render": "report_ref"}[tool])
                if isinstance(ref, str) and ref in result.artifact_refs:
                    refs[ref] = (action, result)
            self._receipts[tool] = refs
        return self._receipts[tool]

    async def _connection_locks(self) -> dict[str, set[str]]:
        if self._locks is None:
            locks: dict[str, set[str]] = defaultdict(set)
            for action, result in await successful_tool_results(
                self.actions, self.artifacts, self.actor, self.task.id, "data.connect"
            ):
                args = await self.tool_args(action)
                sha = (result.data or {}).get("sha256")
                if isinstance(sha, str):
                    path = args["path"]
                    locks[path].add(sha)
                    logical = args.get("logical_source")
                    if isinstance(logical, str):
                        # Registered by ToolGateway after resolving a scope-owned version.
                        self._source_aliases[path].add(logical)
            self._locks = dict(locks)
        return self._locks

    async def tool_args(self, action: Action) -> dict:
        if not action.args_ref:
            raise AnalysisEvidenceError("the tool action has no recorded arguments")
        content = await self.artifacts.read(action.args_ref, self.actor)
        return _JSON_OBJECT.validate_json(content.content)

    async def output(self, key: str, ref: str, media_type: str, source_refs: list[str]):
        metadata = await self.records.get(self.actor.scope_id, ref)
        if metadata.task_id != self.task.id or metadata.media_type != media_type:
            raise AnalysisEvidenceError(f"{key} must be a {media_type} artifact of this task")
        if metadata.source_refs != source_refs:
            raise AnalysisEvidenceError(f"{key} source references do not match its tool receipt")
        return await self.artifacts.read(ref, self.actor)

    async def valid_query_tables(self) -> list[QueryTable]:
        """Collect the task's usable, version-locked tables for uncited numbers."""
        tables = []
        for ref in await self.receipts("data.query"):
            try:
                tables.append(await self.table(ref))
            except (AnalysisEvidenceError, NotFound, ValidationError, UnicodeError, csv.Error):
                continue
        return tables

    def use_columns(self, ref: str, columns: Sequence[str]) -> None:
        self._used_columns[ref].update(columns)

    def take_grain_review_refs(self) -> set[str]:
        refs = set()
        for ref, columns in self._used_columns.items():
            table = self._tables[ref]
            review = table.record.join_grain or {}
            findings = review.get("findings")
            if review.get("status") != "suspected" or not isinstance(findings, list):
                continue
            for finding in findings:
                outputs = finding.get("output_columns") if isinstance(finding, dict) else None
                if isinstance(outputs, list) and any(isinstance(name, str) and name in columns for name in outputs):
                    refs.add(ref)
                    break
        self._used_columns.clear()
        return refs

    async def table(self, ref: str) -> QueryTable:
        if ref in self._tables:
            return self._tables[ref]
        receipt = (await self.receipts("data.query")).get(ref)
        if receipt is None:
            raise AnalysisEvidenceError("query_ref was not returned by a successful data.query on this task")
        _, result = receipt
        metadata = await self.records.get(self.actor.scope_id, ref)
        if metadata.task_id != self.task.id or metadata.media_type != "application/json":
            raise AnalysisEvidenceError("query_ref must identify this task's query record")
        data = (await self.artifacts.read(ref, self.actor)).content
        raw = _JSON_OBJECT.validate_json(data)
        if "source_versions" not in raw:
            raise AnalysisEvidenceError("query record does not carry a locked dataset version")
        record = _QueryRecord.model_validate(raw)
        if record.csv_ref not in result.artifact_refs or metadata.source_refs != [record.csv_ref]:
            raise AnalysisEvidenceError("query record does not point to the CSV returned by its action")
        if record.full_csv != ((result.data or {}).get("full_csv") is True):
            raise AnalysisEvidenceError("query export flag does not match its action receipt")
        if record.stack_review is not None and record.stack_review != (result.data or {}).get("stack_review"):
            raise AnalysisEvidenceError("CSV stack review does not match its query action receipt")

        declared = {str(Path(path.removeprefix("file:")).expanduser().resolve())
                    for path in self.task.input_refs if path.startswith("file:")}
        locks = await self._connection_locks()
        if (not record.source_versions
                or (declared and any(path not in declared and not declared.intersection(self._source_aliases[path])
                                     for path in record.source_versions))
                or any(locks.get(path) != {sha} for path, sha in record.source_versions.items())):
            raise AnalysisEvidenceError("query dataset version does not match this task's locked inputs")

        csv_artifact = await self.records.get(self.actor.scope_id, record.csv_ref)
        if csv_artifact.task_id != self.task.id or csv_artifact.media_type != "text/csv":
            raise AnalysisEvidenceError("the query CSV is outside this task")
        content = (await self.artifacts.read(record.csv_ref, self.actor)).content.decode("utf-8")
        reader = csv.reader(io.StringIO(content))
        if next(reader, None) != record.columns:
            raise AnalysisEvidenceError("query CSV columns do not match the query record")
        rows = list(reader)
        if (any(len(row) != len(record.columns) for row in rows)
                or (not record.row_count_capped and len(rows) != record.row_count)):
            raise AnalysisEvidenceError("query CSV rows do not match the query record")
        table = QueryTable(ref, record, rows)
        self._tables[ref] = table
        return table
