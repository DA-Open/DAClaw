"""Data connectors: connect local tabular files and query them with read-only SQL.

Three tools:

* `data.list` finds tabular files within a user grant.

* `data.connect` registers one CSV / TSV / XLSX / Parquet / DuckDB file as a view in
  this task's DuckDB session and reports its columns.
* `data.query` runs one SELECT (or WITH ... SELECT) over those views, returns a
  bounded preview, and stores the full result plus the SQL as artifacts so a
  later step (or the Verifier) can page through it and re-check the numbers.

Scope and safety:

* The path is checked by ToolGateway before this runs (`data.connect` is in
  `PATH_ARGS`); the connector re-checks that it is a regular file.
* A session is per task attempt: one task cannot see another task's
  sources, and a worker restart simply loses the views (the model reconnects).
* SQL must parse as exactly one SELECT and may not name a file: file-reading
  table functions (`read_csv`, `read_parquet`, `read_text`, `*_scan` ...),
  extension loading and path literals are refused before the query runs. The
  engine independently restricts external access to the files registered by data.connect.
* At most `MAX_ROWS` rows are materialised; the reported `row_count` is the
  exact count when the query allows it, and `row_count_capped` says so.

Artifacts written by `data.query` (in the task's artifact area):

* `query/<id>.json` -- SQL, columns, row_count and the first rows. This is the
  evidence reference the result should cite.
* `query/<id>.csv` -- up to `MAX_ROWS` rows, readable with `artifacts.read`.
"""

from __future__ import annotations

import csv
import io
import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import duckdb

from ...contracts import (
    ActionRef,
    AgentRole,
    ArtifactInput,
    ArtifactRef,
    AuthorizedCall,
    AttemptLease,
    ErrorCode,
    ReconcileResult,
    TaskError,
    ToolResult,
    ToolSpec,
    ToolStatus,
    new_id,
    utcnow,
)
from ...interfaces import ArtifactStore
from ...personal.memory_lookup import VERSIONED_ANALYSIS
from ...order_refunds_recipe import ANALYSIS_CAPABILITY as ORDER_REFUND_ANALYSIS
from ...personal.transform_types import TRANSFORM_CAPABILITY
from ...results.checkers.analysis_evidence import AnalysisEvidenceError, CsvOutputSchema
from ...results.checkers.analysis_preview import PREVIEW_WIDTH, period_disclosures, period_notice
from ...results.checkers.analysis_stack import StackSource, resolve_stack, stack_intent_id
from ...storage.repositories import TaskRepository
from ..local_process import LocalProcessTerminated, run_local_module
from ..parse_client import ParserContainerOOM, parser_image, run_parser

INLINE_ROWS = 20
MAX_ROWS = 10_000
MAX_FULL_CSV_ROWS = 50_000
# A complete artifact must fit the existing single-request artifact download.
MAX_FULL_CSV_BYTES = 5 * 1024 * 1024
INLINE_CHARS = 6_000
MAX_SQL_CHARS = 20_000
MAX_SOURCE_BYTES = 500 * 1024 * 1024
SQL_TIMEOUT_SECONDS = 120
# data.list: how deep to walk a user directory and how many entries to look at.
LIST_DEPTH = 3
LIST_LIMIT = 50
LIST_MAX_SCAN = 5000

_SUFFIXES = {".csv": "csv", ".tsv": "tsv", ".xlsx": "xlsx", ".parquet": "parquet", ".duckdb": "duckdb", ".ddb": "duckdb",
             ".sqlite": "sqlite", ".sqlite3": "sqlite"}
_WORKSHEET_KEY = "sheet:"
# Keywords that parse as SELECT in DuckDB but are not reads (PRAGMA can change
# settings such as enable_external_access). Refused before the query runs.
_NOT_A_READ = re.compile(
    r"^\s*(?:pragma|call|set|attach|detach|copy|export|import|install|load|use|begin|commit|rollback)\b",
    re.IGNORECASE,
)
_COMMENT = re.compile(r"^\s*(?:--[^\n]*\n|/\*.*?\*/\s*)", re.DOTALL)
# DuckDB can read files from SQL. The task may query the views data.connect
# registered, nothing else, so these names and path literals are refused before
# the statement runs (the connector never opens a file on the model's behalf).
_FILE_FUNCS = re.compile(
    r"\b(?:read_csv|read_csv_auto|read_parquet|read_json|read_json_auto|read_ndjson|read_text|read_blob|"
    r"read_arrow|parquet_scan|csv_scan|json_scan|ndjson_scan|sqlite_scan|postgres_scan|mysql_scan|"
    r"iceberg_scan|delta_scan|glob|sniff_csv|parquet_metadata|parquet_schema|query_table)\b",
    re.IGNORECASE,
)
_STRING_LITERAL = re.compile(
    rb"(?:[eEnN]|[uU]&)?'(?:[^']|'')*'|\$(?P<tag>[a-zA-Z_0-9]*)\$.*?\$(?P=tag)\$",
    re.DOTALL,
)
_PATH_LITERAL = re.compile(rb"[/\\~]|\.(?:csv|tsv|parquet|json|jsonl|ndjson|db|duckdb|xlsx|gz|zst)", re.IGNORECASE)
_ASCII_CLEANUP_LITERAL = re.compile(r"\[\^(?:[a-zA-Z0-9 _-]*[a-zA-Z]-[a-zA-Z][a-zA-Z0-9 _-]*)\]")


def _failed(code: ErrorCode, message: str) -> ToolResult:
    return ToolResult(status=ToolStatus.FAILED, error=TaskError(code=code, message=message))


def _int_arg(args: dict[str, Any], name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(args.get(name, default))
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer") from None
    return max(low, min(value, high))


def _identifier(text: str) -> str:
    """A safe view name: ascii letters, digits and underscore, not starting with a digit."""
    name = re.sub(r"[^0-9a-zA-Z_]+", "_", text).strip("_").lower() or "data"
    if name[0].isdigit():
        name = "t_" + name
    return name[:48]


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _view_name(label: str, used: set[str]) -> str:
    base = _identifier(label)
    name = base
    index = 2
    while name in used:
        name = f"{base}_{index}"
        index += 1
    used.add(name)
    return name


def _literal(path: Path) -> str:
    """A single-quoted SQL string literal; DuckDB doubles the quote."""
    return "'" + str(path).replace("'", "''") + "'"


@dataclass
class _Session:
    """One attempt's authorized catalog. Connections live in the SQL child."""

    views: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class DataRegistration:
    path: Path
    table: str
    tables: dict[str, str] | None = None
    logical_source: str | None = None


@dataclass(frozen=True)
class ReadonlySource:
    """One file a read-only run may touch, and how its views were named."""

    path: Path
    kind: str
    primary: str
    tables: dict[str, str] | None = None


@dataclass(frozen=True)
class ReadonlyResult:
    columns: list[str]
    rows: list[tuple]
    row_count: int
    capped: bool
    csv: str | None = None


class FullCsvLimit(ValueError):
    """An explicit export cannot produce a complete artifact within its limits."""


class _BoundedCsvBuffer(io.StringIO):
    size = 0

    def write(self, text: str) -> int:
        self.size += len(text.encode("utf-8"))
        if self.size > MAX_FULL_CSV_BYTES:
            raise FullCsvLimit(f"complete CSV exceeds the {MAX_FULL_CSV_BYTES:,}-byte limit")
        return super().write(text)


def file_digest(path: Path) -> str:
    """sha256 of the file as it is now, read in 1 MiB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def open_readonly(sources: list[ReadonlySource]) -> duckdb.DuckDBPyConnection:
    """A DuckDB connection holding exactly these sources, nothing else.

    Paths outside the sources are refused by DuckDB itself; the SQL text is
    checked separately by run_readonly. Views are rebuilt from the recorded
    mapping, so the SQL a baseline stored still resolves.
    """
    con = _restricted_connection([source.path for source in sources])
    try:
        for index, source in enumerate(sources):
            _create_source_views(con, source, index)
    except (duckdb.Error, ValueError, OSError):
        con.close()
        raise
    return con


def _restricted_connection(paths: list[Path], *, threads=2):
    for path in paths:
        if path.stat().st_size > MAX_SOURCE_BYTES:
            raise ValueError(f"file is larger than {MAX_SOURCE_BYTES} bytes")
    allowed = [str(path) for path in paths]
    allowed.extend(f"{path}.wal" for path in paths if path.suffix.lower() in (".duckdb", ".ddb"))
    con = duckdb.connect(":memory:", config={"threads": str(threads), "memory_limit": "512MB",
                                             "max_temp_directory_size": "1024MB",
                                             "allow_persistent_secrets": "false"})
    try:
        # Local workers send one JSON reply on stdout, even for slow scans.
        con.execute("SET enable_progress_bar_print = false")
        con.execute("SET allowed_paths = ?", [allowed])
        con.execute("SET enable_external_access = false")
    except duckdb.Error:
        con.close()
        raise
    return con


def _create_source_views(con: duckdb.DuckDBPyConnection, source: ReadonlySource, index: int) -> None:
    if source.kind == "xlsx":
        _bind_recorded_workbook(con, source)
        return
    if source.kind == "sqlite":
        from ..sqlite_snapshot import read_tables

        snapshots = read_tables(source.path)
        if not source.tables or snapshots.keys() != source.tables.keys():
            raise ValueError("SQLite source tables changed")
        for label, view in source.tables.items():
            con.register(view, snapshots[label])
        return
    if source.kind == "duckdb":
        alias = f"source_db_{index}"
        con.execute(f"ATTACH {_literal(source.path)} AS {alias} (READ_ONLY)")
        rows = con.execute(
            "SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = ? "
            "ORDER BY schema_name, table_name",
            [alias],
        ).fetchall()
        current = {table if schema == "main" else f"{schema}.{table}": (schema, table) for schema, table in rows}
        if source.tables is None or set(current) != set(source.tables):
            raise ValueError("source tables changed")
        for label, view in source.tables.items():
            schema, table = current[label]
            con.execute(
                f"CREATE VIEW {_quoted(view)} AS SELECT * FROM {alias}.{_quoted(schema)}.{_quoted(table)}"
            )
        return
    reader = {"csv": "read_csv_auto", "tsv": "read_csv_auto", "parquet": "read_parquet"}[source.kind]
    options = ", delim='\t'" if source.kind == "tsv" else ""
    con.execute(
        f"CREATE VIEW {_quoted(source.primary)} AS SELECT * FROM {reader}({_literal(source.path)}{options})"
    )


def _source(meta: dict) -> ReadonlySource:
    return ReadonlySource(Path(meta["path"]), meta["kind"], meta["primary"], meta["tables"])


def _worksheet_view(title, view, table):
    return {"title": title, "table": view, "row_count": table.num_rows,
            "columns": [column[:96] for column in table.column_names[:8]], "column_count": table.num_columns}


def _bind_recorded_workbook(con: duckdb.DuckDBPyConnection, source: ReadonlySource) -> list[dict] | None:
    from ..workbook import excel_table, excel_tables

    tables = source.tables
    if not tables or tables == {source.primary: source.primary}:
        # Older receipts named only a SQL view and did not record a sheet title.
        con.register(source.primary, excel_table(source.path))
        return None
    views = {key.removeprefix(_WORKSHEET_KEY): view for key, view in tables.items() if key.startswith(_WORKSHEET_KEY)}
    primary = [title for title, view in views.items() if view == source.primary]
    if len(views) != len(tables) or len(primary) != 1 or len(set(views.values())) != len(views):
        raise ValueError("invalid recorded worksheet aliases")
    titles = primary + [title for title in views if title != primary[0]]
    sheets, _ = excel_tables(source.path, titles)
    descriptions = []
    for title, table in sheets.items():
        con.register(views[title], table)
        descriptions.append(_worksheet_view(title, views[title], table))
    return descriptions


def _discover_workbook(con: duckdb.DuckDBPyConnection, path: Path, name: str, used: set[str]) -> dict:
    from ..workbook import excel_tables

    try:
        sheets, limited = excel_tables(path)
    except ValueError as exc:
        raise ValueError(f"{exc}; data.profile lists the available worksheet titles without replacing the first sheet") from exc
    tables = {}
    worksheets = []
    for title, table in sheets.items():
        if isinstance(table, str):
            worksheets.append({"title": title, "reason": table})
            continue
        view = _view_name(f"{name}_{_identifier(title)}", used) if tables else name
        con.register(view, table)
        # Distinguish a new single-sheet catalog whose title equals its SQL
        # alias from the old first-sheet-only {alias: alias} representation.
        tables[_WORKSHEET_KEY + title] = view
        worksheets.append(_worksheet_view(title, view, table))
    return tables, {"worksheets": worksheets, "worksheet_list_limited": limited}


def _list_scope(con, name: str, columns, rows: int) -> str:
    """Profile small list-valued sources without assuming what an empty list means."""
    if not 0 < rows <= MAX_ROWS:
        return ""
    arrays = [(i, _quoted(col["name"])) for i, col in enumerate(columns, 1)
              if col["type"].endswith("[]")][:8]
    if not arrays:
        return ""
    fields = ", ".join(f"count(*) FILTER (WHERE {col} IS NULL), count(*) FILTER (WHERE len({col}) = 0)"
                       for _, col in arrays)
    # Individual empty counts do not show whether omissions coincide. The
    # intersection is an upper bound only for positive membership in *all* lists.
    if len(arrays) > 1:
        condition = " AND ".join(f"len({col}) > 0" for _, col in arrays)
        fields += f", count(*) FILTER (WHERE {condition})"
    counts = con.execute(f"SELECT {fields} FROM {_quoted(name)}").fetchone()
    affected = [f"#{i} NULL={counts[2*j]}, []={counts[2*j+1]}" for j, (i, _) in enumerate(arrays)
                if counts[2*j+1]]
    if not affected:
        return ""
    joint = ""
    if len(affected) == len(arrays) > 1:
        joint = f" Positive membership in all listed columns can cover at most {counts[-1]}/{rows} rows."
    return ("\nList columns (1-based): " + "; ".join(affected) + "." + joint +
            " [] has len(list)=0 and no members. Check coverage and semantics before excluding rows.")


def register_source(path: Path, kind: str, hint: str, catalog: list[dict], registration: dict | None) -> dict:
    existing = [_source(meta) for meta in catalog]
    used = {view for source in existing for view in (source.tables or {source.primary: source.primary}).values()}
    name = _view_name(hint, used) if registration is None else registration["table"]
    if registration is not None and name in used:
        raise ValueError("previously registered table name is already in use")
    used.add(name)
    index = len(existing)
    with _restricted_connection([source.path for source in existing] + [path]) as con:
        for i, source in enumerate(existing):
            _create_source_views(con, source, i)
        tables = {name: name}
        workbook = {}
        if kind == "xlsx" and registration is None:
            tables, workbook = _discover_workbook(con, path, name, used)
        elif kind == "xlsx":
            tables = registration["tables"] or tables
            if any(view != name and view in used for view in tables.values()):
                raise ValueError("previously registered worksheet alias is already in use")
            worksheets = _bind_recorded_workbook(con, ReadonlySource(path, kind, name, tables))
            if worksheets is not None:
                workbook = {"worksheets": worksheets, "worksheet_list_limited": False}
        elif kind == "sqlite":
            from ..sqlite_snapshot import read_tables

            snapshots = read_tables(path)
            tables = {label: _view_name(f"{name}_{label}", used) if i else name
                      for i, label in enumerate(snapshots)}
            if registration is not None and tables != registration["tables"]:
                raise ValueError("SQLite source tables changed")
            for label, view in tables.items():
                con.register(view, snapshots[label])
            # These names are already loaded. Expose complete, compact secondary
            # schemas without another catalog query or any sample values.
            hints = []
            room = 1024
            for label, view in tables.items():
                if view == name:
                    continue
                fields = snapshots[label].column_names
                if not all(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,95}", field) for field in fields):
                    continue
                hint = f"\n{view} columns: " + ", ".join(fields)
                if len(hint) <= room:
                    hints.append(hint)
                    room -= len(hint)
            if hints:
                workbook["extra_schema"] = "".join(hints)
        elif kind == "duckdb":
            alias = f"source_db_{index}"
            con.execute(f"ATTACH {_literal(path)} AS {alias} (READ_ONLY)")
            rows = con.execute("SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = ? "
                               "ORDER BY schema_name, table_name", [alias]).fetchall()
            if not rows:
                raise ValueError("the database has no tables")
            tables = {}
            previous = registration["tables"] if registration else None
            for schema, table in rows:
                label = table if schema == "main" else f"{schema}.{table}"
                if previous is None:
                    view = _view_name(f"{name}_{label}", used) if tables else name
                else:
                    view = previous.get(label)
                    if view is None or (view != name and view in used):
                        raise ValueError("the source tables no longer match the previous connection")
                    used.add(view)
                tables[label] = view
                con.execute(f"CREATE VIEW {_quoted(view)} AS SELECT * FROM {alias}.{_quoted(schema)}.{_quoted(table)}")
            if previous is not None and tables != previous:
                raise ValueError("the source tables no longer match the previous connection")
        else:
            _create_source_views(con, ReadonlySource(path, kind, name, tables), index)
        digest = file_digest(path)
        columns, rows = _describe(con, name)
        if kind == "parquet" and (list_note := _list_scope(con, name, columns, rows)):
            workbook["list_scope"] = list_note
    return {"path": str(path), "kind": kind, "primary": name, "tables": tables,
            "columns": columns, "row_count": rows, "sha256": digest, "size_bytes": path.stat().st_size} | workbook


def run_readonly(con: duckdb.DuckDBPyConnection, sql: str, *, full_csv: bool = False) -> ReadonlyResult:
    """Run one read-only statement under the same gate as data.query."""
    problem = _check_select(con, sql)
    if problem is not None:
        raise ValueError(problem)
    if full_csv:
        cursor = con.execute(sql)
        columns = [str(column[0]) for column in cursor.description]
        buffer = _BoundedCsvBuffer()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(columns)
        rows = []
        while batch := cursor.fetchmany(128):
            if len(rows) + len(batch) > MAX_FULL_CSV_ROWS:
                raise FullCsvLimit(f"complete CSV exceeds the {MAX_FULL_CSV_ROWS:,}-row limit")
            writer.writerows(batch)
            rows.extend(batch)
        return ReadonlyResult(columns=columns, rows=rows, row_count=len(rows), capped=False, csv=buffer.getvalue())
    rows, columns = _run(con, sql, MAX_ROWS)
    total, capped = _count(con, sql, len(rows))
    return ReadonlyResult(columns=columns, rows=rows, row_count=total, capped=capped)


async def query_readonly(sources, statements, *, preview=None, rows=None, digests=None, series_columns=False,
                         authority=None, full_csv=False, quality_review=False, stack_schema=None):
    request = {
        "sources": [asdict(source) | {"path": str(source.path)} for source in sources],
        "statements": statements, "preview": preview, "rows": rows, "digests": digests or {},
    }
    if series_columns:
        request["series_columns"] = True
    if full_csv:
        request["full_csv"] = True
    if quality_review:
        request["quality_review"] = True
    if stack_schema is not None:
        request["stack_schema"] = stack_schema
    return await _sql_process(request, authority)


async def _sql_process(request, authority=None):
    request["isolate_network"] = os.environ.get("DARAOS_HARNESS_SQL_NETWORK_ISOLATION") == "1"
    if parser_image():
        operation = "query" if "statements" in request else "connect"
        result = await run_parser(operation, request, authority, timeout=SQL_TIMEOUT_SECONDS)
    else:
        result = await run_local_module("harness.tools.connectors.data_sql", request,
                                        timeout=SQL_TIMEOUT_SECONDS, prefix="daraos-sql-")
    if "memory_limit" in result:
        raise duckdb.OutOfMemoryException(result["memory_limit"])
    if "csv_limit" in result:
        raise FullCsvLimit(result["csv_limit"])
    if "invalid" in result:
        raise ValueError(result["invalid"])
    if "error" in result:
        raise duckdb.Error(result["error"])
    return result["result"]


DATA_LIST = ToolSpec(
    name="data.list",
    description=(
        "List the data files you are allowed to connect (CSV, TSV, Parquet, DuckDB), with their "
        "size. Use this when the task does not name a path, then pass one of the returned paths "
        "to data.connect."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Only return paths containing this text (case-insensitive).",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200,
                "description": "How many paths to return (default 50).",
            },
        },
        "additionalProperties": False,
    },
    read_only=True,
    side_effects=False,
    idempotent=True,
)


DATA_CONNECT = ToolSpec(
    name="data.connect",
    description=(
        "Register a local CSV, TSV, XLSX, Parquet or DuckDB file for this task. "
        "For XLSX use the returned visible worksheet aliases to select the right sheet. "
        "Use data.query to read rows."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Path of the file to connect."},
            "name": {"type": "string", "description": "Optional table name; default from the file name."},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    read_only=True,
    side_effects=False,
    idempotent=True,
)

DATA_QUERY = ToolSpec(
    name="data.query",
    description=(
        "Run one read-only DuckDB SQL query (SELECT or WITH ... SELECT) over the tables connected in this task. "
        "Use explicit AS aliases for computed columns. "
        "Returns columns, the exact row count and a preview; the full result and the SQL are stored as "
        "artifacts. For an explicitly requested complete CSV, set full_csv=true. Cite the returned query_ref."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "sql": {"type": "string", "minLength": 1, "maxLength": MAX_SQL_CHARS},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200,
                "description": f"Preview rows to return (default {INLINE_ROWS}).",
            },
            "full_csv": {"type": "boolean", "description":
                         f"Require a complete CSV of up to {MAX_FULL_CSV_ROWS:,} rows and 5 MiB. Does not change preview size."},
        },
        "required": ["sql"],
        "additionalProperties": False,
    },
    read_only=True,
    side_effects=False,
    idempotent=True,
)


class _Base:
    spec: ToolSpec

    async def reconcile(self, action: ActionRef) -> ReconcileResult:
        # Local and synchronous: a call either finished or raised.
        return ReconcileResult(status="unsupported", detail=f"{self.spec.name} has no remote state")


class DataConnector(_Base):
    """`data.connect`; the query connector shares this connector's sessions."""

    spec = DATA_CONNECT

    def __init__(self, artifacts: ArtifactStore, *, tasks: TaskRepository | None = None, versions=None, dialogue=None) -> None:
        self._artifacts = artifacts
        self._tasks = tasks
        self._versions = versions
        self._dialogue = dialogue
        self._sessions: dict[tuple[str, str, str], _Session] = {}

    # -- session -----------------------------------------------------------

    def has_session(self, lease: AttemptLease) -> bool:
        return (lease.scope_id, lease.task_id, lease.attempt_id) in self._sessions

    def registered_sources(self, lease: AttemptLease) -> tuple[DataRegistration, ...]:
        session = self._sessions.get((lease.scope_id, lease.task_id, lease.attempt_id))
        if session is None:
            return ()
        return tuple(
            DataRegistration(Path(meta["path"]), name, meta["tables"], meta.get("logical_source"))
            for name, meta in session.views.items()
        )

    async def restore(
        self, lease: AttemptLease, call: AuthorizedCall, sources: list[DataRegistration],
    ) -> ToolResult | None:
        """Rebuild an attempt's catalog using the gateway's reauthorized sources."""
        restored = False
        try:
            for source in sources:
                args = {"path": str(source.path), "logical_source": source.logical_source}
                result = await self._connect(call.model_copy(update={"args": args}), source)
                if result.status is not ToolStatus.SUCCEEDED:
                    return result
            restored = True
            return None
        finally:
            if not restored:
                self.release(lease)

    def release(self, lease: AttemptLease) -> None:
        self._sessions.pop((lease.scope_id, lease.task_id, lease.attempt_id), None)

    def close(self) -> None:
        self._sessions.clear()

    # -- one entry point for both tools ------------------------------------

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        if call.tool == DATA_QUERY.name:
            return await self._query(call)
        return await self._connect(call)

    async def _connect(self, call: AuthorizedCall, source: DataRegistration | None = None) -> ToolResult:
        path = Path(str(call.args.get("path", ""))).expanduser().resolve()
        if not path.is_file():
            return _failed(ErrorCode.NOT_FOUND, f"no such file: {call.args.get('path')}")
        kind = _SUFFIXES.get(path.suffix.lower())
        if kind is None:
            return _failed(
                ErrorCode.INVALID_REQUEST,
                f"unsupported file type {path.suffix!r}; connect CSV, TSV, XLSX, Parquet or DuckDB",
            )
        if path.stat().st_size > MAX_SOURCE_BYTES:
            return _failed(ErrorCode.INVALID_REQUEST, f"file is larger than {MAX_SOURCE_BYTES} bytes")
        key = (call.scope_id, call.task_id, call.attempt_id)
        previous = self._sessions.get(key)
        sources = previous.views if previous else {}
        for name, meta in sources.items():
            if meta["path"] == str(path):
                return _connected(name, meta, reused=True)

        try:
            meta = await _sql_process({
                "path": str(path), "kind": kind, "name": str(call.args.get("name") or path.stem),
                "catalog": list(sources.values()),
                "registration": {"table": source.table, "tables": source.tables} if source else None,
            }, call)
        except TimeoutError:
            return _failed(ErrorCode.DEADLINE_EXCEEDED, "SQL executor exceeded its time limit")
        except ParserContainerOOM as exc:
            return _failed(ErrorCode.PARSER_OOM, str(exc))
        except duckdb.OutOfMemoryException as exc:
            return _failed(ErrorCode.LIMITS_EXCEEDED, str(exc))
        except LocalProcessTerminated as exc:
            return _failed(ErrorCode.TOOL_ERROR, str(exc))
        except (duckdb.Error, OSError, ValueError) as exc:
            return _failed(ErrorCode.INVALID_REQUEST, _short(f"cannot connect {path.name}: {exc}"))
        if call.args.get("logical_source"):
            meta["logical_source"] = call.args["logical_source"]
        name = meta["primary"]
        self._sessions[key] = _Session({**sources, name: meta})
        return _connected(name, meta, reused=False)

    # -- data.query --------------------------------------------------------

    async def _stack_sources(self, task, views):
        selected = list(dict.fromkeys(str(Path(ref.removeprefix("file:")).expanduser().resolve())
                                      for ref in task.input_refs if ref.startswith("file:")))
        if not 2 <= len(selected) <= 12:
            raise AnalysisEvidenceError("select_two_to_twelve_tabular_inputs")
        sources = []
        for path in selected:
            matches = [view for view in views if path in (view["path"], view.get("logical_source"))]
            if len(matches) != 1:
                raise AnalysisEvidenceError("connect_each_selected_source_once")
            view = matches[0]
            if len(view["tables"]) != 1:
                raise AnalysisEvidenceError("confirm_sheet_or_table_for_each_source")
            filename = Path(view.get("logical_source") or path).name
            parts = self._versions.private_parts(path) if self._versions else ()
            if parts:
                row = await self._dialogue.lookup("attachments", parts[2]) if self._dialogue and len(parts) >= 4 else None
                if (not row or not row["ready"] or row["scope_id"] != task.scope_id or row["actor_id"] != task.actor_id
                        or (path != row["logical"] and Path(path).parent != Path(row["logical"]).parent)):
                    raise AnalysisEvidenceError("source_names_unavailable")
                filename = row["name"]
            sources.append(StackSource(view["primary"], filename, tuple(col["name"] for col in view["columns"])))
        return sources

    async def _query(self, call: AuthorizedCall) -> ToolResult:
        sql = str(call.args.get("sql", "")).strip()
        try:
            limit = _int_arg(call.args, "limit", INLINE_ROWS, 1, 200)
        except ValueError as exc:
            return _failed(ErrorCode.INVALID_REQUEST, str(exc))
        session = self._sessions.get((call.scope_id, call.task_id, call.attempt_id))
        if session is None or not session.views:
            return _failed(ErrorCode.INVALID_REQUEST, "connect a table with data.connect before querying")
        versions = {}
        task = await self._tasks.get(call.scope_id, call.task_id) if self._tasks else None
        if self._versions:
            role = call.agent_role or AgentRole.MAIN
            for meta in session.views.values():
                physical = Path(meta["path"])
                logical = meta.get("logical_source", physical)
                if task and task.capability_ref == TRANSFORM_CAPABILITY:
                    logical = physical
                try:
                    resolved = (await self._versions.resolve_task_read(task, logical) if task
                                else await self._versions.resolve_read(call.scope_id, logical, role))
                    if resolved != physical:
                        raise PermissionError("a connected dataset advanced to a different revision")
                except PermissionError as exc:
                    return _failed(ErrorCode.FORBIDDEN, str(exc))
        if task:
            if task.capability_ref in VERSIONED_ANALYSIS or task.capability_ref == ORDER_REFUND_ANALYSIS:
                versions = {source["path"]: source["sha256"] for source in session.views.values()}
        full_csv = call.args.get("full_csv", False)
        if type(full_csv) is not bool or (full_csv and not versions):
            return _failed(ErrorCode.INVALID_REQUEST, "full_csv requires a boolean and a version-locked analysis task")
        review_options = {}
        stack_intent, stack_problem = None, None
        schema = None
        if versions:
            review_options["quality_review"] = True
            try:
                schema = CsvOutputSchema.from_goal(task.goal)
            except AnalysisEvidenceError:
                schema = None  # The final verifier rejects malformed output declarations.
            if not (schema and schema.stack) and (stack_intent := stack_intent_id(task.goal)):
                try:
                    schema = resolve_stack(task.goal, await self._stack_sources(task, session.views.values()),
                                           output_columns=schema.columns if schema else None)
                except AnalysisEvidenceError as exc:
                    stack_problem = str(exc)
            if schema is not None and schema.stack is not None:
                review_options["stack_schema"] = schema.model_dump(mode="json")
        try:
            result, = await query_readonly([_source(meta) for meta in session.views.values()], [sql], preview=limit,
                                           digests=versions, series_columns=bool(versions), authority=call,
                                           **({"full_csv": True} if full_csv else {}), **review_options)
            if versions and "series_numeric_columns" not in result:
                return _failed(ErrorCode.TOOL_ERROR, "SQL executor did not return versioned query column metadata")
        except FullCsvLimit as exc:
            return _failed(ErrorCode.LIMITS_EXCEEDED, str(exc))
        except ValueError as exc:
            return _failed(ErrorCode.INVALID_REQUEST, str(exc))
        except TimeoutError:
            return _failed(ErrorCode.DEADLINE_EXCEEDED, "SQL executor exceeded its time limit")
        except ParserContainerOOM as exc:
            return _failed(ErrorCode.PARSER_OOM, str(exc))
        except duckdb.OutOfMemoryException as exc:
            return _failed(ErrorCode.LIMITS_EXCEEDED, str(exc))
        except (duckdb.Error, OSError) as exc:
            message = _short(f"query failed: {exc}")
            hint = " DuckDB try_strptime(text, [fmt1, fmt2]) uses the first match or returns NULL."
            # The SQL worker preserves the exception type in its message.
            if isinstance(exc, duckdb.Error) and len(message) + len(hint) <= 400:
                detail = str(exc)
                if detail.startswith((
                    "ConversionException: Conversion Error: invalid timestamp field format:",
                    "ConversionException: Conversion Error: invalid date field format:",
                )) or (detail.startswith('InvalidInputException: Invalid Input Error: Could not parse string "')
                       and '" according to format specifier "' in detail and "^\nError:" in detail):
                    message += hint
                elif detail == "BinderException: Binder Error: Cardinality can only operate on MAPs":
                    message += " If input is a LIST, len(list) counts all slots and list_count(list) non-NULL items."
            return _failed(ErrorCode.TOOL_ERROR, message)
        if stack_intent:
            review = result.get("stack_review")
            if schema and review and review.get("contract") == schema.stack_digest():
                result["stack_review"] = review | {"intent": stack_intent}
            else:
                result["stack_review"] = {"intent": stack_intent, "status": "unknown",
                                          "reason": stack_problem or "parser_has_no_matching_review"}
        columns, total, capped = result["columns"], result["row_count"], result["capped"]
        csv_bytes = result["csv"].encode("utf-8")
        if full_csv and (result.get("full_csv") is not True or capped
                         or total > MAX_FULL_CSV_ROWS or len(csv_bytes) > MAX_FULL_CSV_BYTES):
            return _failed(ErrorCode.TOOL_ERROR, "SQL executor did not return a complete bounded CSV")
        query_id = new_id("q")
        source_paths = dict.fromkeys(
            path for source in session.views.values()
            for path in (source["path"], source.get("logical_source")) if path
        )
        source_refs = [f"file:{path}" for path in source_paths]
        csv_ref = await self._artifacts.put(
            ArtifactInput(
                scope_id=call.scope_id,
                task_id=call.task_id,
                name=f"query/{query_id}.csv",
                media_type="text/csv",
                content=csv_bytes,
                source_refs=[f"sql:{query_id}", f"action:{call.action_id}", *source_refs],
            )
        )
        evidence = {
            "query_id": query_id,
            "sql": sql,
            "columns": columns,
            "numeric_columns": result["numeric_columns"],
            "row_count": total,
            "row_count_capped": capped,
            "csv_ref": csv_ref.id,
            "created_at": utcnow().isoformat(),
        }
        if versions:
            evidence.update(source_versions=versions, series_numeric_columns=result["series_numeric_columns"])
        if full_csv:
            evidence["full_csv"] = True
        grain = result.get("join_grain")
        if grain:
            evidence["join_grain"] = grain
        quality = {key: result[key] for key in ("data_quality", "stack_review", "join_coverage") if key in result}
        evidence.update(quality)
        json_ref = await self._artifacts.put(
            ArtifactInput(
                scope_id=call.scope_id,
                task_id=call.task_id,
                name=f"query/{query_id}.json",
                media_type="application/json",
                content=json.dumps(evidence, ensure_ascii=False, indent=2).encode("utf-8"),
                source_refs=[csv_ref.id],
            )
        )
        # The model needs the reference to cite it; the preview alone does not carry it.
        export = ("Full CSV ready. Only if it meets the request, use this query_ref as the sole submit_result.evidence entry.\n"
                  if full_csv else "")
        prefix = (f"query_ref: {json_ref.id}\n" + export + _grain_summary(grain) + _quality_summary(quality)
                  + _normalization_note(sql))
        guide = ""
        if versions and task.capability_ref in VERSIONED_ANALYSIS:
            guide = _citation_guide(columns, result["series_numeric_columns"], total, limit, query_ref=json_ref.id)
        # Do not displace preview rows or truncate previously intact evidence.
        room = INLINE_CHARS - len(prefix) - len(result["preview"])
        bindable = bool(guide) and len(guide) <= room
        if guide and not bindable:
            guide = _citation_guide(columns, result["series_numeric_columns"], total, limit)
            if len(guide) > room:
                guide = ""
        review = _calculation_review(quality, room - len(guide))
        periods, blocked = {}, {}
        if bindable:
            periods, blocked = period_disclosures(
                result["csv"], columns, min(total, limit), room - len(guide) - len(review) - 1)
        notice = period_notice(periods) + "\n" if periods else ""
        header = prefix + guide + review + notice
        preview = result["preview"]
        # A short lookup can fit in full even when individual definitions were clipped.
        # Never displace a citation, omit a row or expand beyond the requested preview.
        if (versions and not full_csv and not guide and not capped and total <= limit
                and "..." in preview and len(result["csv"]) <= INLINE_CHARS and "\r" not in result["csv"]):
            rows = csv.reader(io.StringIO(result["csv"]))
            next(rows)  # column names
            expanded = _render(columns, [tuple(row) for row in rows], total, capped, width=INLINE_CHARS)
            if len(header) + len(expanded) <= INLINE_CHARS:
                preview = expanded
        summary = header + preview
        if len(summary) > INLINE_CHARS:
            summary = _truncated_preview(header, preview)
        return ToolResult(
            status=ToolStatus.SUCCEEDED,
            summary=summary,
            data={
                "query_id": query_id,
                "query_ref": json_ref.id,
                "columns": columns,
                "row_count": total,
                "row_count_capped": capped,
                **({"citation_rows": min(total, limit)} if bindable else {}),
                **({"citation_columns": [i for i, name in enumerate(columns, 1) if name != "period"
                                         and name in result["series_numeric_columns"] and columns.count(name) == 1]}
                   if bindable else {}),
                **({"citation_periods": periods} if periods else {}),
                **({"citation_blocked": blocked} if blocked else {}),
            } | ({"join_grain": grain} if grain else {}) | ({"full_csv": True} if full_csv else {}) | quality,
            artifact_refs=[json_ref.id, csv_ref.id],
        )


class DataQueryConnector(DataConnector):
    """The query tool, sharing one session registry with the connect tool."""

    spec = DATA_QUERY

    def __init__(self, connect: DataConnector) -> None:
        self._sessions = connect._sessions
        self._artifacts = connect._artifacts
        self._tasks = connect._tasks
        self._versions = connect._versions
        self._dialogue = connect._dialogue


class DataListConnector(DataConnector):
    """@@data.list@@: the data files this user's directories contain."""

    spec = DATA_LIST

    def __init__(self, connect: DataConnector) -> None:
        self._sessions = connect._sessions
        self._artifacts = connect._artifacts
        self._versions = connect._versions

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        try:
            limit = _int_arg(call.args, "limit", LIST_LIMIT, 1, 200)
        except ValueError as exc:
            return _failed(ErrorCode.INVALID_REQUEST, str(exc))
        pattern = str(call.args.get("pattern") or "").strip().lower()
        roots = [Path(root) for root in (call.allowed_paths or [])]
        if not roots:
            return ToolResult(
                status=ToolStatus.SUCCEEDED,
                summary=(
                    "No directories are allowed for this user, so there is nothing to list. "
                    "Ask the user to add one to their permissions."
                ),
                data={"files": [], "roots": [], "truncated": False},
            )
        excluded = self._versions.root if self._versions else None
        found, truncated = _scan(roots, pattern, limit, exclude=excluded)
        if self._versions:
            derived = await self._versions.derived_list(call.scope_id, call.agent_role or AgentRole.MAIN)
            found.extend(row for row in derived if not pattern or pattern in str(row[0]).lower())
            found.sort(key=lambda row: str(row[0]))
            truncated = truncated or len(found) > limit
            found = found[:limit]
        if not found:
            where = ", ".join(str(root) for root in roots)
            suffix = f" matching {pattern!r}" if pattern else ""
            return ToolResult(
                status=ToolStatus.SUCCEEDED,
                summary=f"No CSV, TSV, XLSX, Parquet or DuckDB files{suffix} under: {where}",
                data={"files": [], "roots": [str(r) for r in roots], "truncated": False},
            )
        lines = [f"{len(found)} data file(s)" + (" (list truncated; raise limit or add pattern)" if truncated else "") + ":", ""]
        lines.append("| path | size | modified |")
        lines.append("|---|---|---|")
        for path, size, modified in found:
            lines.append(f"| {path} | {_size(size)} | {modified} |")
        lines.append("")
        lines.append("Pass one of these paths to data.connect.")
        return ToolResult(
            status=ToolStatus.SUCCEEDED,
            summary="\n".join(lines),
            data={
                "files": [str(path) for path, _, _ in found],
                "roots": [str(root) for root in roots],
                "truncated": truncated,
            },
        )


def data_connectors(artifacts: ArtifactStore, *, tasks: TaskRepository | None = None, versions=None, dialogue=None) -> list:
    """The data tools, sharing one session registry."""
    connect = DataConnector(artifacts, tasks=tasks, versions=versions, dialogue=dialogue)
    return [connect, DataQueryConnector(connect), DataListConnector(connect)]


# -- helpers -------------------------------------------------------------------


def _grain_summary(review):
    if not review:
        return ""
    if review["status"] == "suspected":
        findings = "; ".join(
            f'{row["table"]}.{json.dumps(row["column"][:120], ensure_ascii=False)} repeats from '
            f'{row["other_table"]} on {row["matched_keys"]} matched key(s), up to {row["max_matches"]} matches per key'
            for row in review["findings"]
        )
        return (f"JOIN grain review: possible repeated sum input. {findings}. "
                "Check the requested grain and join-key multiplicity. If the right side only tests existence, "
                "consider EXISTS; otherwise check whether pre-aggregation at the business key is appropriate.\n")
    if review["status"] == "unknown":
        return f'JOIN grain review: unknown ({review["reason"]}); verify the join grain independently.\n'
    return ""


def _normalization_note(sql: str) -> str:
    if re.search(r"\bregexp_replace\s*\(", sql, flags=re.IGNORECASE) and _ASCII_CLEANUP_LITERAL.search(sql):
        return ("Identity review: an ASCII-only cleanup can merge unrelated non-Latin names or leave empty keys. "
                "Check original labels and corroborating keys in the leading groups before using the ranking.\n")
    return ""


def _calculation_review(quality, room):
    lines = []
    if overlap := quality.get("join_coverage", {}).get("many_to_many"):
        lines.append(f"Many-to-many: {overlap['keys']} shared key(s) produce {overlap['pairs']} matched "
                     "pairs before projection. Check the intended row grain before calculating fields.")
    if profile := quality.get("data_quality"):
        if invalid := profile.get("nonfinite"):
            counts = ", ".join(f"column {x['position']} ({x['rows']} rows)" for x in invalid[:4])
            lines.append(f"Non-finite numeric results in {profile['scope']}: {counts}. Check calculated fields.")
        if union := profile.get("union"):
            lines.append("UNION export: check field alignment, units and category mappings across inputs.")
            if union["deduplicates"]:
                lines.append("A UNION removes duplicate rows. Check the requested row multiplicity.")
            if not union["ordered"]:
                lines.append("No final ORDER BY. Check whether the task requires a particular row order.")
    note = "".join(line + "\n" for line in lines)
    return note if len(note) <= room else ""


def _quality_summary(quality):
    lines = []
    if review := quality.get("stack_review"):
        detail = (f"source row counts {json.dumps(review['source_rows'], ensure_ascii=False)}"
                  if review["status"] == "matched" else review["reason"])
        lines.append(f"Declared CSV stack: {review['status']} ({detail}).")
        if review["status"] != "matched":
            lines.append("Keep source identity, legitimate repeats and missing values. Use only declared conversions.")
    if profile := quality.get("data_quality"):
        # Zero alone is a normal observation. Retain all counts on the receipt,
        # but spend context on the distinction only where some data is absent.
        if columns := [row for row in profile["columns"] if row["null"] or row["blank"]]:
            shown = "; ".join(f"{row['name'][:48]!r} null={row['null']}, blank={row['blank']}, zero={row['zero']}"
                              for row in columns[:4])
            lines.append(f"Value counts in {profile['scope']} ({profile['rows']} rows): {shown}.")
            lines.append("Do not infer zero from missing data without an explicit rule.")
    if coverage := quality.get("join_coverage"):
        counts = "; ".join(f"{side['table']} unmatched={side['unmatched_rows']}/{side['rows']}, "
                           f"missing key={side['missing_key_rows']}, repeated keys={side['repeated_keys']}"
                           for side in coverage["sides"])
        lines.append(f"Join key coverage before the join: {counts}. Key matches alone do not prove entity identity.")
    return "\n".join([*lines, ""]) if lines else ""


def _describe(con: duckdb.DuckDBPyConnection, name: str) -> tuple[list[dict[str, str]], int]:
    columns = [
        {"name": str(row[0]), "type": str(row[1])}
        for row in con.execute(f"DESCRIBE {_quoted(name)}").fetchall()
    ]
    rows = int(con.execute(f"SELECT count(*) FROM {_quoted(name)}").fetchone()[0]) if columns else 0
    return columns, rows


def _strip_comments(sql: str) -> str:
    text = sql
    while True:
        match = _COMMENT.match(text)
        if not match:
            return text
        text = text[match.end():]


def _path_literal_position(sql: str) -> str | None:
    # DuckDB gives UTF-8 offsets for opening string tokens. Starting from a
    # token prevents a closing quote from capturing arithmetic outside strings.
    encoded = sql.encode("utf-8")
    for offset, kind in duckdb.tokenize(sql):
        if kind == duckdb.token_type.string_const:
            literal = _STRING_LITERAL.match(encoded, offset)
            # A complete escape-string separator contains only whitespace, never a path.
            if literal and re.fullmatch(rb"[eE]'(?:\\[nrt])+'", literal[0]):
                continue
            if literal and _PATH_LITERAL.search(literal[0]):
                # Point to the token in the submitted SQL without echoing its contents.
                prefix = encoded[:offset].decode("utf-8")
                line = prefix.count("\n") + 1
                column = len(prefix.rsplit("\n", 1)[-1]) + 1
                return f"line {line}, column {column}"
    return None


def _check_select(con: duckdb.DuckDBPyConnection, sql: str) -> str | None:
    if not sql:
        return "sql is required"
    if len(sql) > MAX_SQL_CHARS:
        return f"sql is longer than {MAX_SQL_CHARS} characters"
    head = _strip_comments(sql)
    if _NOT_A_READ.match(head):
        return "only SELECT queries are allowed"
    if _FILE_FUNCS.search(sql):
        return "sql may not read files: query the tables registered by data.connect"
    if position := _path_literal_position(sql):
        return ("sql may not name a file path: query the tables registered by data.connect. "
                f"Check the string at {position}. For text cleanup, use lower, trim or replace on observed text.")
    try:
        statements = con.extract_statements(sql)
    except duckdb.Error as exc:
        details = _short(str(exc))
        return (f"cannot parse sql: {details}. For aliases, use explicit AS and a simple or double-quoted identifier. "
                "Correct the indicated expression and reuse valid query receipts where possible.")
    if len(statements) != 1:
        return f"run one statement at a time (got {len(statements)})"
    if statements[0].type != duckdb.StatementType.SELECT:
        return f"only SELECT queries are allowed (got {statements[0].type.name})"
    return None


def _run(con: duckdb.DuckDBPyConnection, sql: str, cap: int) -> tuple[list[tuple], list[str]]:
    cursor = con.execute(sql)
    columns = [str(d[0]) for d in (cursor.description or [])]
    rows = cursor.fetchmany(cap + 1)
    return rows[:cap], columns


def _count(con: duckdb.DuckDBPyConnection, sql: str, fetched: int) -> tuple[int, bool]:
    """Exact row count when the query can be wrapped, else what was fetched."""
    try:
        total = int(con.execute(f"SELECT count(*) FROM ({sql}) AS _q").fetchone()[0])
    except duckdb.Error:
        return fetched, fetched >= MAX_ROWS
    return total, total > fetched


def _to_csv(columns: list[str], rows: list[tuple]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow(["" if value is None else value for value in row])
    return buffer.getvalue()


def _cell(value: Any, width: int = PREVIEW_WIDTH) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\n", " ").replace("|", "\\|")
    return text if len(text) <= width else text[: width - 1] + "..."


def _citation_guide(columns: list[str], numeric: list[str], total: int, limit: int, *, query_ref: str = "") -> str:
    if not total or not numeric or columns.count("period") != 1:
        return ""
    positions = [str(i) for i, name in enumerate(columns, 1)
                 if name != "period" and name in numeric and columns.count(name) == 1]
    if not positions or (not query_ref and total == 1 and len(positions) == 1):
        return ""
    preview = min(total, limit)
    rows = "row 0" if preview == 1 else f"rows 0–{preview - 1}"
    indexes = ", ".join(positions[:8]) + (", …" if len(positions) > 8 else "")
    hint = "da-ref: query_ref, column name, row, exact period."
    if query_ref:
        row = "0" if preview == 1 else "<row0>"
        col = positions[0] if len(positions) == 1 else "<column1>"
        template = "{{cell:" + query_ref + ":" + row + ":" + col + "}}"
        hint = f"{template} inserts the exact amount and da-ref."
        if "<" in template:
            hint += " Fill indexes from preview."
    return f"Preview {rows}. Numeric columns (1-based): {indexes}. {hint}\n"


def _truncated_preview(header: str, preview: str) -> str:
    # _render puts each row on one line. Count from the tail so metadata and headers never count.
    room = max(0, INLINE_CHARS - len(header))
    boundary = preview.rfind("\n", 0, room + 1)
    kept = preview[:boundary if boundary >= 0 else room]
    if shown := re.match(r"[\d,]+ rows(?: \(capped\))?; showing (\d+)\.", kept):
        count = max(0, int(shown[1]) - preview.count("\n", len(kept)))
        kept = kept[:shown.start(1)] + str(count) + kept[shown.end(1):]
    return header[:INLINE_CHARS] + kept + "\n[preview truncated; read the csv artifact for the rows]"


def _render(columns: list[str], rows: list[tuple], total: int, capped: bool, *, width: int = PREVIEW_WIDTH) -> str:
    count = f"{total:,} rows" + (" (capped)" if capped else "")
    if not rows:
        return f"{count}; no rows returned. Columns: {', '.join(columns) or '(none)'}"
    lines = [f"{count}; showing {len(rows)}. Columns: {', '.join(columns)}", ""]
    lines.append("| " + " | ".join(columns) + " |")
    lines.append("|" + "|".join("---" for _ in columns) + "|")
    for row in rows:
        lines.append("| " + " | ".join(_cell(value, width) for value in row) + " |")
    return "\n".join(lines)


def _connected(name: str, meta: dict[str, Any], *, reused: bool) -> ToolResult:
    columns = meta.get("columns") or []
    head = f"Table {name} ({meta['kind']}, {meta['row_count']:,} rows)"
    if reused:
        head += " -- already connected"
    body = ", ".join(f"{c['name']} {c['type']}" for c in columns) or "(no columns)"
    tables = meta["tables"].values()
    worksheets = meta.get("worksheets")
    workbook = {}
    if worksheets is not None:
        lines = ["Visible worksheets (the first keeps the primary alias):"]
        for sheet in worksheets:
            title = json.dumps(sheet["title"], ensure_ascii=False)
            if "table" not in sheet:
                lines.append(f"- {title}: unavailable ({sheet['reason']})")
                continue
            preview = json.dumps(sheet["columns"][:4], ensure_ascii=False)
            if len(preview) > 180:
                preview = preview[:180] + "…"
            lines.append(f"- {title} → {sheet['table']} ({sheet['row_count']:,} rows; column preview: {preview})")
        limited = meta["worksheet_list_limited"]
        if limited:
            lines.append("Other visible worksheets were omitted by the workbook limit.")
        # The full legacy primary schema remains in structured data.
        body = body[:1200] + (" [column preview truncated]" if len(body) > 1200 else "")
        body += "\n" + "\n".join(lines)
        workbook = {"worksheets": worksheets, "worksheet_list_limited": limited}
    elif len(tables) > 1:
        body += f"\nAlso registered from this file: {', '.join(t for t in tables if t != meta['primary'])}"
        extra = meta.get("extra_schema", "")
        if extra and len(head) + len(body) + len(extra) + 16 <= INLINE_CHARS:
            body += extra
    if not reused and (scope := meta.get("list_scope")) and len(head) + len(body) + len(scope) + 16 <= INLINE_CHARS:
        body += scope
    return ToolResult(
        status=ToolStatus.SUCCEEDED,
        summary=f"{head}\nColumns: {body}",
        data={
            "table": name,
            "columns": columns,
            "row_count": meta["row_count"],
            "tables": meta["tables"],
            "kind": meta["kind"],
            "sha256": meta.get("sha256"),
            "size_bytes": meta.get("size_bytes"),
        } | workbook,
    )


def _scan(roots: list[Path], pattern: str, limit: int, *, exclude=None) -> tuple[list[tuple[Path, int, str]], bool]:
    """Data files under `roots`, sorted by path, at most `limit` of them."""
    found: list[tuple[Path, int, str]] = []
    scanned = 0
    for root in roots:
        if exclude and root.is_relative_to(exclude):
            continue
        candidates: list[Path] = []
        if root.is_file():
            candidates = [root] if root.suffix.lower() in _SUFFIXES else []
        else:
            try:
                stack = [(root, 0)]
                while stack and scanned < LIST_MAX_SCAN:
                    current, depth = stack.pop()
                    for entry in sorted(current.iterdir(), key=lambda e: e.name):
                        if entry.name.startswith(".") or entry.is_symlink() or (exclude and entry == exclude):
                            continue
                        scanned += 1
                        if entry.is_dir():
                            if depth + 1 <= LIST_DEPTH:
                                stack.append((entry, depth + 1))
                        elif entry.suffix.lower() in _SUFFIXES and entry.is_file():
                            candidates.append(entry)
                        if scanned >= LIST_MAX_SCAN:
                            break
            except OSError:
                continue
        for path in candidates:
            if pattern and pattern not in str(path).lower():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            found.append((path, stat.st_size, _mtime(stat.st_mtime)))
    found.sort(key=lambda item: str(item[0]))
    return found[:limit], len(found) > limit


def _mtime(ts: float) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} GB"


def _short(text: str, limit: int = 400) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "..."


__all__ = [
    "DATA_CONNECT",
    "DATA_LIST",
    "DATA_QUERY",
    "DataConnector",
    "DataListConnector",
    "DataQueryConnector",
    "data_connectors",
]
