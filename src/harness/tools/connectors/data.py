"""Data connectors: connect local tabular files and query them with read-only SQL.

Three tools:

* `data.list` finds tabular files within a user grant.

* `data.connect` registers CSV / TSV / XLSX / Parquet / DuckDB or read-only SQLite / pg_dump snapshots in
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

import asyncio
import codecs
import csv
import io
import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from weakref import WeakValueDictionary

import duckdb

from .data_preparation import (
    _literal, _quoted, comparison_hints, join_candidates, mark_driver_candidates, prepare_sources,
    preparation_summary, register_date_parser, register_label_key,
)

from ...analysis_cohorts import cohort_limits, predictive_question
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
from ...analysis_request import (
    DRIVER_QUESTION, OUTCOME_QUESTION, analysis_request, event_window_request, monthly_request,
)
from ...capabilities.analysis import VERSIONED_ANALYSIS
from ...order_refunds_recipe import ANALYSIS_CAPABILITY as ORDER_REFUND_ANALYSIS
from ...personal.transform_types import TRANSFORM_CAPABILITY
from ...results.checkers.analysis_evidence import AnalysisEvidenceError, CsvOutputSchema, PREDICTION_CITATION, SQL_GOAL_TAG
from ...results.checkers.analysis_preview import PREVIEW_WIDTH, period_disclosures, period_notice
from ...results.checkers.analysis_stack import StackSource, resolve_stack, stack_intent_id
from ...storage.repositories import TaskRepository
from ..local_process import LocalProcessTerminated, run_local_module
from ..parse_client import ParserContainerOOM, parser_image, run_parser
from .science import MAX_SCIENCE_FEATURES, validate_science

INLINE_ROWS = 20
MAX_ROWS = 10_000
MAX_FULL_CSV_ROWS = 50_000
MAX_SCIENCE_CELLS = 1_000_000
# A complete artifact must fit the existing single-request artifact download.
MAX_FULL_CSV_BYTES = 5 * 1024 * 1024
INLINE_CHARS = 6_000
MAX_SQL_CHARS = 20_000
MAX_SOURCE_BYTES = 500 * 1024 * 1024
MAX_LEGACY_CSV_BYTES = 8 * 1024 * 1024
SQL_TIMEOUT_SECONDS = 120
# data.list: how deep to walk a user directory and how many entries to look at.
LIST_DEPTH = 3
LIST_LIMIT = 50
LIST_MAX_SCAN = 5000

_SUFFIXES = {".csv": "csv", ".tsv": "tsv", ".xlsx": "xlsx", ".parquet": "parquet", ".duckdb": "duckdb", ".ddb": "duckdb",
             ".sqlite": "sqlite", ".sqlite3": "sqlite", ".pgdump": "pgdump"}
_WORKSHEET_KEY = "sheet:"
_GRID_KEY = "grid:"
_TEXT_KEY = "delimited_text:"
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


def _default_table_name(stem: str) -> str:
    token = re.search(r"(?:^|[._-])([a-f0-9]{32,64}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})(?:$|[._-])",
                      stem, re.IGNORECASE)
    return "src_" + token[1][:6].lower() if token else stem


def _view_name(label: str, used: set[str]) -> str:
    base = _identifier(label)
    name = base
    index = 2
    while name in used:
        name = f"{base}_{index}"
        index += 1
    used.add(name)
    return name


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
    grid_requested: bool = False
    sha256: str | None = field(default=None, compare=False)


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


def open_readonly(sources: list[ReadonlySource], *, digests: dict[str, str] | None = None) -> duckdb.DuckDBPyConnection:
    """A DuckDB connection holding exactly these sources, nothing else.

    Paths outside the sources are refused by DuckDB itself; the SQL text is
    checked separately by run_readonly. Views are rebuilt from the recorded
    mapping, so the SQL a baseline stored still resolves.
    """
    con = _restricted_connection([source.path for source in sources])
    try:
        register_label_key(con)
        register_date_parser(con)
        for index, source in enumerate(sources):
            decoded = _create_source_views(con, source, index)
            expected = (digests or {}).get(str(source.path))
            if decoded and expected and decoded != expected:
                raise ValueError("source changed during CSV decoding")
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
        con.execute("SET enable_progress_bar_print = false")
        # DuckDB's first Python parameter bind imports pandas in each fresh
        # executor. Quote the same admitted paths as the source readers do.
        con.execute("SET allowed_paths = [" + ", ".join(map(_literal, allowed)) + "]")
        con.execute("SET enable_external_access = false")
    except duckdb.Error:
        con.close()
        raise
    return con


def duckdb_relations(con, path: Path, alias: str) -> dict[str, str]:
    """One catalog for DA and DE. Bind only ordinary tables, never views."""
    con.execute(f"ATTACH {_literal(path)} AS {_quoted(alias)} (READ_ONLY)")
    rows = con.execute("SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = ? "
                       "ORDER BY schema_name, table_name", [alias]).fetchall()
    if not rows:
        raise ValueError("the database has no tables")
    relations = {}
    for schema, table in rows:
        label = table if schema == "main" else f"{schema}.{table}"
        if label in relations:
            raise ValueError("database table names are ambiguous across schemas")
        relations[label] = ".".join(map(_quoted, (alias, schema, table)))
    return relations


def _legacy_csv(path: Path, delimiter: str) -> tuple[bytes, list[str], str] | None:
    """Only accept strong Chinese header evidence, never guess from a round trip alone."""
    problem = "ambiguous or damaged CSV encoding; export the original as UTF-8"
    with path.open("rb") as stream:
        # DuckDB can silently skip a malformed header during dialect detection.
        # Inspect just the first line; an incomplete UTF-8 character at the cap is fine.
        first = stream.readline(8192)
        if first.isascii():
            return None
        try:
            codecs.getincrementaldecoder("utf-8")().decode(first)
            return None
        except UnicodeDecodeError:
            if not first.endswith(b"\n") or first.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
                raise ValueError(problem) from None
        raw = first + stream.read(max(0, MAX_LEGACY_CSV_BYTES + 1 - len(first)))
    if len(raw) > MAX_LEGACY_CSV_BYTES:
        raise ValueError("non-UTF-8 CSV exceeds 8 MiB; export as UTF-8")
    try:
        text = raw.decode("gb18030")
        if (re.search(rb"(?:[\xe4-\xe9][\x80-\xbf]{2}){2}", raw)
                or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ue000-\uf8ff\ufffd]", text)
                or text.encode("gb18030") != raw):
            raise ValueError(problem)
        header = next(csv.reader([first.decode("gb18030")], delimiter=delimiter, strict=True))
        # GB2312 level-one Hanzi occupy B0A1-D7F9. Count only whole characters.
        common = [sum(b"\xb0\xa1" <= c.encode("gb2312", "strict") <= b"\xd7\xf9"
                      for c in field if "\u4e00" <= c <= "\u9fff") for field in header]
    except (UnicodeError, csv.Error, StopIteration):
        raise ValueError(problem) from None
    if len(header) > 256 or sum(n >= 2 for n in common) < 2 or not all(map(str.strip, header)):
        raise ValueError(problem)
    return text.encode(), header, hashlib.sha256(raw).hexdigest()


def _text_header(path, delimiter, legacy):
    if legacy is not None:
        header = legacy[1]
    else:
        # Check just the first physical line. Do not let sniffing skip it or
        # silently invent field names for missing or duplicate labels.
        with path.open("rb") as stream:
            first = stream.readline(65537)
        if len(first) > 65536:
            raise ValueError("delimited_text requires a single header line up to 64 KiB")
        try:
            header = next(csv.reader([first.decode("utf-8-sig")], delimiter=delimiter, strict=True))
        except (UnicodeError, csv.Error, StopIteration) as exc:
            raise ValueError("delimited_text requires a valid single-line header") from exc
    keys = {label.strip().casefold() for label in header}
    if not keys or "" in keys or len(keys) != len(header):
        raise ValueError("delimited_text requires distinct non-empty column names on the first line")
    return header


def bind_delimited(con, path: Path, kind: str, name: str, *, temporary=False, as_text=False) -> str | None:
    """Share decoding across DA, replay, profiling and DE. Type inference is the default."""
    delimiter = "\t" if kind == "tsv" else ","
    legacy = _legacy_csv(path, delimiter)
    if as_text:
        header = _text_header(path, delimiter, legacy)
    # Don't let dialect sniffing silently turn ragged data into one text column.
    text_options = ", all_varchar=true, comment='', quote='\"', escape='\"'" if as_text else ""
    if legacy is None:
        options = ", delim='\t'" if kind == "tsv" else ""
        if as_text:
            options = f", delim={_literal(delimiter)}, header=true, skip=0, strict_mode=true{text_options}"
        view = "TEMP VIEW" if temporary else "VIEW"
        con.execute(f"CREATE {view} {_quoted(name)} AS SELECT * FROM read_csv_auto({_literal(path)}{options})")
        if as_text and con.table(name).columns != header:
            raise ValueError("ambiguous CSV/TSV header; check first-line names")
        return None
    content, header, digest = legacy
    # Do not extend the querying connection's allowed paths. Stream into its memory budget.
    with TemporaryDirectory(prefix="dara-csv-") as directory:
        copy = Path(directory) / "input.csv"
        with copy.open("xb") as file:
            file.write(content)
        with _restricted_connection([copy], threads=1) as reader:
            sql = (f"SELECT * FROM read_csv_auto({_literal(copy)}, delim={_literal(delimiter)}, "
                   f"header=true, skip=0, strict_mode=true{text_options})")
            try:
                with reader.execute(sql).to_arrow_reader(4096) as batches:
                    if batches.schema.names != header:
                        raise ValueError("ambiguous CSV header; export as UTF-8")
                    con.from_arrow(batches).create(name)
            except duckdb.InvalidInputException:
                raise ValueError("invalid non-UTF-8 CSV structure; check quoting and column counts") from None
    return digest


def snapshot_tables(kind: str, path: Path):
    if kind == "pgdump":
        from ..postgres_snapshot import read_tables
    elif kind == "sqlite":
        from ..sqlite_snapshot import read_tables
    else:
        raise ValueError("unsupported snapshot type")
    return read_tables(path)


def _bind_snapshot(con, kind, view, table):
    if kind == "sqlite":
        from agent.data_agent.engine import materialize_sqlite_table

        materialize_sqlite_table(con, view, table)
    else:
        con.register(view, table)


def _create_source_views(con: duckdb.DuckDBPyConnection, source: ReadonlySource, index: int) -> str | None:
    if source.kind == "xlsx":
        _bind_recorded_workbook(con, source)
        return
    if source.kind in ("sqlite", "pgdump"):
        snapshots = snapshot_tables(source.kind, source.path)
        if not source.tables or snapshots.keys() != source.tables.keys():
            raise ValueError("snapshot source tables changed")
        for label, view in source.tables.items():
            _bind_snapshot(con, source.kind, view, snapshots[label])
        return
    if source.kind == "duckdb":
        current = duckdb_relations(con, source.path, f"source_db_{index}")
        if source.tables is None or set(current) != set(source.tables):
            raise ValueError("source tables changed")
        for label, view in source.tables.items():
            con.execute(f"CREATE VIEW {_quoted(view)} AS SELECT * FROM {current[label]}")
        return
    if source.kind in ("csv", "tsv"):
        as_text = source.tables == {_TEXT_KEY: source.primary}
        if not as_text and source.tables is not None and source.tables != {source.primary: source.primary}:
            raise ValueError("invalid recorded delimited table or read mode")
        return bind_delimited(con, source.path, source.kind, source.primary, as_text=as_text)
    if source.kind != "parquet":
        raise ValueError("unsupported data source")
    con.execute(f"CREATE VIEW {_quoted(source.primary)} AS SELECT * FROM read_parquet({_literal(source.path)})")


def _source(meta: dict) -> ReadonlySource:
    return ReadonlySource(Path(meta["path"]), meta["kind"], meta["primary"], meta["tables"])


def _worksheet_view(title, view, table, notes):
    metadata = table.schema.metadata or {}
    spans = metadata.get(b"dara_value_spans")
    return {"title": title, "table": view, "row_count": table.num_rows,
            **({"uncached_formulas": notes[title]} if title in notes else {}),
            **({"layout": "grid"} if metadata.get(b"dara_layout") == b"grid" else {}),
            **({"value_spans": spans.decode().split(",")} if spans else {}),
            "columns": [column[:96] for column in table.column_names[:8]], "column_count": table.num_columns}


def _bind_recorded_workbook(con: duckdb.DuckDBPyConnection, source: ReadonlySource, *, evidence=False) -> dict:
    from ..workbook import excel_table, excel_tables

    tables = source.tables
    if not tables or tables == {source.primary: source.primary}:
        # Older receipts named only a SQL view and did not record a sheet title.
        con.register(source.primary, excel_table(source.path))
        return {}
    views = {key.partition(":")[2]: view for key, view in tables.items() if key.startswith((_WORKSHEET_KEY, _GRID_KEY))}
    grids = [key.removeprefix(_GRID_KEY) for key in tables if key.startswith(_GRID_KEY)]
    primary = [title for title, view in views.items() if view == source.primary]
    if len(views) != len(tables) or len(primary) != 1 or len(set(views.values())) != len(views):
        raise ValueError("invalid recorded worksheet aliases")
    titles = primary + [title for title in views if title != primary[0]]
    notes = {}
    sheets, omitted = excel_tables(source.path, titles, grid_titles=grids,
                                  formula_notes=notes if evidence else None)
    descriptions = []
    for title, table in sheets.items():
        con.register(views[title], table)
        descriptions.append(_worksheet_view(title, views[title], table, notes))
    return {"worksheets": descriptions, "worksheet_list_limited": omitted, "recorded_only": True}


def _discover_workbook(con: duckdb.DuckDBPyConnection, path: Path, name: str, used: set[str], *, grid=False):
    from ..workbook import _HeaderIssue, excel_tables

    notes = {}
    try:
        sheets, limited = excel_tables(path, grid_fallback=grid, formula_notes=notes)
    except _HeaderIssue as exc:
        raise ValueError(f"{exc}; retry data.connect with xlsx_grid=true for _row and A,B,... text columns; "
                         "data.profile lists the available worksheet titles") from exc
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
        description = _worksheet_view(title, view, table, notes)
        tables[(_GRID_KEY if description.get("layout") == "grid" else _WORKSHEET_KEY) + title] = view
        worksheets.append(description)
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


def register_source(path: Path, kind: str, hint: str, catalog: list[dict], registration: dict | None,
                    *, prepare: bool = False) -> dict:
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
        decoded_digest = None
        if kind in ("xlsx", "xlsx_grid") and registration is None:
            # The parser request carries the opt-in. Receipts keep the file kind
            # and pin the exact layout per sheet, including mixed workbooks.
            tables, workbook = _discover_workbook(con, path, name, used, grid=kind == "xlsx_grid")
            kind = "xlsx"
        elif kind == "xlsx":
            tables = registration["tables"] or tables
            if any(view != name and view in used for view in tables.values()):
                raise ValueError("previously registered worksheet alias is already in use")
            workbook = _bind_recorded_workbook(con, ReadonlySource(path, kind, name, tables), evidence=True)
        elif kind in ("sqlite", "pgdump"):
            snapshots = snapshot_tables(kind, path)
            tables = {label: _view_name(f"{name}_{label}", used) if i else name
                      for i, label in enumerate(snapshots)}
            if registration is not None and tables != registration["tables"]:
                raise ValueError("snapshot source tables changed")
            for label, view in tables.items():
                _bind_snapshot(con, kind, view, snapshots[label])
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
            relations = duckdb_relations(con, path, f"source_db_{index}")
            tables = {}
            previous = registration["tables"] if registration else None
            for label, relation in relations.items():
                if previous is None:
                    view = _view_name(f"{name}_{label}", used) if tables else name
                else:
                    view = previous.get(label)
                    if view is None or (view != name and view in used):
                        raise ValueError("the source tables no longer match the previous connection")
                    used.add(view)
                tables[label] = view
                con.execute(f"CREATE VIEW {_quoted(view)} AS SELECT * FROM {relation}")
            if previous is not None and tables != previous:
                raise ValueError("the source tables no longer match the previous connection")
        else:
            # Pin the mode in the existing table map so replays use the same
            # reader without changing file kind or adding a second view.
            if kind in ("csv_text", "tsv_text") and registration is None:
                kind = kind.removesuffix("_text")
                tables = {_TEXT_KEY: name}
            elif kind in ("csv", "tsv") and registration is not None and registration["tables"] is not None:
                tables = registration["tables"]
            decoded_digest = _create_source_views(con, ReadonlySource(path, kind, name, tables), index)
        digest = file_digest(path)
        if decoded_digest:
            if decoded_digest != digest:
                raise ValueError("source changed during CSV decoding")
            workbook["inferred_encoding"] = "GB18030"
        columns, rows = _describe(con, name)
        if kind == "parquet" and (list_note := _list_scope(con, name, columns, rows)):
            workbook["list_scope"] = list_note
        if prepare:
            workbook["de_review"] = prepare_sources(con, tables)
    return {"path": str(path), "kind": kind, "primary": name, "tables": tables,
            "columns": columns, "row_count": rows, "sha256": digest, "size_bytes": path.stat().st_size} | workbook


def run_readonly(con: duckdb.DuckDBPyConnection, sql: str, *, full_csv: bool = False, science=False) -> ReadonlyResult:
    """Run one read-only statement under the same gate as data.query."""
    problem = _check_select(con, sql)
    if problem is not None:
        raise ValueError(problem)
    if full_csv:
        cursor = con.execute(sql)
        columns = [str(column[0]) for column in cursor.description]
        if science and len(columns) > 64:
            raise FullCsvLimit("science input exceeds 64 columns")
        buffer = _BoundedCsvBuffer()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(columns)
        rows = []
        while batch := cursor.fetchmany(128):
            if len(rows) + len(batch) > MAX_FULL_CSV_ROWS:
                raise FullCsvLimit(f"complete CSV exceeds the {MAX_FULL_CSV_ROWS:,}-row limit")
            if science and (len(rows) + len(batch)) * len(columns) > MAX_SCIENCE_CELLS:
                raise FullCsvLimit(
                    f"science input exceeds {MAX_SCIENCE_CELLS:,} cells. At {len(columns)} columns "
                    f"the cell limit permits {MAX_SCIENCE_CELLS // len(columns):,} rows. "
                    "Project only required columns; reduce predictors before dropping observations."
                )
            writer.writerows(batch)
            rows.extend(batch)
        return ReadonlyResult(columns=columns, rows=rows, row_count=len(rows), capped=False, csv=buffer.getvalue())
    cursor = con.execute(sql)
    columns = [str(d[0]) for d in (cursor.description or [])]
    rows = cursor.fetchmany(MAX_ROWS + 1)
    # A complete fetch is already an exact count. Do not re-run an expensive
    # aggregate (or a volatile query) just to count the same result.
    total, capped = _count(con, sql, MAX_ROWS) if len(rows) > MAX_ROWS else (len(rows), False)
    return ReadonlyResult(columns=columns, rows=rows[:MAX_ROWS], row_count=total, capped=capped)


async def query_readonly(sources, statements, *, preview=None, rows=None, digests=None, series_columns=False,
                         authority=None, full_csv=False, quality_review=False, stack_schema=None, science=None,
                         query_pair=None):
    request = {
        "sources": [asdict(source) | {"path": str(source.path)} for source in sources],
        "statements": statements, "preview": preview, "rows": rows, "digests": digests or {},
    }
    if science is not None:
        request["science"] = science
    if series_columns:
        request["series_columns"] = True
    if full_csv:
        request["full_csv"] = True
    if quality_review:
        request["quality_review"] = True
    if stack_schema is not None:
        request["stack_schema"] = stack_schema
    if (query_pair is not None and digests and len(statements) == 1 and not parser_image()
            and not full_csv and science is None and stack_schema is None):
        row = await query_pair.submit(request, _sql_process)
        if row is not None:
            if "memory_limit" in row:
                raise duckdb.OutOfMemoryException(row["memory_limit"])
            if "invalid" in row:
                raise ValueError(row["invalid"])
            if "error" in row:
                raise duckdb.Error(row["error"])
            return [row]
    if query_pair is not None:
        # Incompatible previews or stack review: do not double the process memory budget.
        query_pair.close()
        async with query_pair.serial:
            return await _sql_process(request, authority)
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
    description="If no path is given, list authorized data files and sizes. Pass a returned path to data.connect.",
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
        "Connect CSV, TSV, XLSX, Parquet, SQLite, DuckDB or single-table .pgdump. "
        "Read via data.query using returned table/sheet aliases."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description":
                     "Exact project:// or selected path without file:. No IDs."},
            "name": {"type": "string", "description": "Table alias. Defaults to filename."},
            "delimited_text": {"type": "boolean", "description": (
                "CSV/TSV first connect: VARCHAR for decimals/IDs, blanks NULL. "
                "Unique nonempty headers."
            )},
            "xlsx_grid": {"type": "boolean", "description": (
                "XLSX first connect: irregular grids use 1-based _row, A,B,... text, "
                "retain header and gaps. Regular sheets unchanged."
            )},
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
        'One read-only DuckDB SELECT on connected views. AS "alias". '
        'Batch independent queries. Cite query_ref.'
    ),
    input_schema={
        "type": "object",
        "properties": {
            "science": {"type": "object", "description": (
                f"SQL ≤{MAX_FULL_CSV_ROWS:,} rows, 5 MiB, {MAX_SCIENCE_CELLS:,} cells. "
                f"features:[columns] ≤{MAX_SCIENCE_FEATURES}. method: describe, pearson (2), "
                "distribution (optional group ≤10), correlations (2-10 numeric), associations (target:y), "
                "group_test (target:y, one category, 2-10 groups n>=5), ols (target:y, optional within,cluster). "
                "paired_window: unique key:ID/day:date, group:event column (NULL otherwise, mixed if conflicting), "
                "daily additive features, window_days:1-366 each side excluding anchor. Single event or "
                "event_policy:first_isolated (>2 windows apart). "
                "stratified: key:ID,group:baseline,target:y,features:[0/1/NULL columns], optional uptake:0-1. "
                "Dated: full roster LEFT JOIN one row per ID/item, features:[last use date], "
                "window:{start,end,active_on,observed,candidate}. ISO [start,end), columns for last activity, "
                "complete tracking (1=yes,0/NULL=unknown), item. Last dates as of end. Never assume tracking. "
                "distribution through stratified: significant_digits:3-12. diagnostics:true for group_test,ols,stratified. "
                "Prediction: gaussian_nb,logistic_regression,linear_regression. key,target,split (train/predict) "
                "or test_size. For prose keep:[key,period]. Optional seed,score_all,output,probability_for:label_column,"
                "calibrate_sigmoid,var_smoothing,components:[cols],weights:[model,...]."
            )},
            "sql": {"type": "string", "minLength": 1, "maxLength": MAX_SQL_CHARS},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Preview rows"},
            "full_csv": {"type": "boolean", "description": f"Complete CSV ≤{MAX_FULL_CSV_ROWS:,} rows, 5 MiB"},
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
        self._connect_locks: WeakValueDictionary[tuple[str, str, str], asyncio.Lock] = WeakValueDictionary()

    def _connect_lock(self, call: AuthorizedCall) -> asyncio.Lock:
        key = (call.scope_id, call.task_id, call.attempt_id)
        return self._connect_locks.setdefault(key, asyncio.Lock())

    # -- session -----------------------------------------------------------

    def has_session(self, lease: AttemptLease) -> bool:
        return (lease.scope_id, lease.task_id, lease.attempt_id) in self._sessions

    def registered_sources(self, lease: AttemptLease) -> tuple[DataRegistration, ...]:
        session = self._sessions.get((lease.scope_id, lease.task_id, lease.attempt_id))
        if session is None:
            return ()
        return tuple(
            DataRegistration(Path(meta["path"]), name, meta["tables"], meta.get("logical_source"),
                             meta.get("grid_requested", False))
            for name, meta in session.views.items()
        )

    async def restore(
        self, lease: AttemptLease, call: AuthorizedCall, sources: list[DataRegistration],
    ) -> ToolResult | None:
        """Rebuild an attempt's catalog using the gateway's reauthorized sources."""
        async with self._connect_lock(call):
            if self.has_session(lease):
                return None
            staged = _Session()
            for source in sources:
                args = {"path": str(source.path), "logical_source": source.logical_source}
                result = await self._connect(call.model_copy(update={"args": args}), source, staged=staged)
                if result.status is not ToolStatus.SUCCEEDED:
                    return result
            if staged.views:
                self._sessions[lease.scope_id, lease.task_id, lease.attempt_id] = staged
            return None

    def release(self, lease: AttemptLease) -> None:
        self._sessions.pop((lease.scope_id, lease.task_id, lease.attempt_id), None)

    def close(self) -> None:
        self._sessions.clear()

    # -- one entry point for both tools ------------------------------------

    async def execute(self, call: AuthorizedCall, *, query_pair=None) -> ToolResult:
        if call.tool == DATA_QUERY.name:
            return await self._query(call, query_pair=query_pair)
        async with self._connect_lock(call):
            return await self._connect(call)

    async def _connect(
        self, call: AuthorizedCall, source: DataRegistration | None = None, *, staged: _Session | None = None,
    ) -> ToolResult:
        path = Path(str(call.args.get("path", ""))).expanduser().resolve()
        if not path.is_file():
            return _failed(ErrorCode.NOT_FOUND, f"no such file: {call.args.get('path')}")
        kind = _SUFFIXES.get(path.suffix.lower())
        grid = call.args.get("xlsx_grid", False)
        if type(grid) is not bool or (grid and kind != "xlsx"):
            return _failed(ErrorCode.INVALID_REQUEST, "xlsx_grid must be boolean and true only for XLSX")
        as_text = call.args.get("delimited_text", False)
        if type(as_text) is not bool or (as_text and kind not in ("csv", "tsv")):
            return _failed(ErrorCode.INVALID_REQUEST, "delimited_text must be boolean and true only for CSV/TSV")
        if kind is None:
            return _failed(
                ErrorCode.INVALID_REQUEST,
                f"unsupported file type {path.suffix!r}; connect CSV, TSV, XLSX, Parquet, SQLite, .pgdump or DuckDB",
            )
        if path.stat().st_size > MAX_SOURCE_BYTES:
            return _failed(ErrorCode.INVALID_REQUEST, f"file is larger than {MAX_SOURCE_BYTES} bytes")
        key = (call.scope_id, call.task_id, call.attempt_id)
        previous = staged if staged is not None else self._sessions.get(key)
        sources = previous.views if previous else {}
        expected = source.sha256 if source else call.expected_source_sha256
        for name, meta in sources.items():
            if meta["path"] == str(path):
                if expected and meta.get("sha256") != expected:
                    return _failed(ErrorCode.FORBIDDEN, "the selected snapshot has changed")
                if source and kind in ("csv", "tsv", "xlsx"):
                    recorded = source.tables if source.tables is not None else {name: name}
                    if source.table != name or recorded != meta["tables"]:
                        return _failed(ErrorCode.INVALID_REQUEST, "conflicting recorded table or read mode")
                    # Receipts with the same timestamp may replay in either order.
                    # An omitted flag on a retry cannot revoke a matching opt-in.
                    if kind == "xlsx" and source.grid_requested:
                        meta["grid_requested"] = True
                if kind in ("csv", "tsv") and "delimited_text" in call.args:
                    if as_text != (_TEXT_KEY in meta["tables"]):
                        return _failed(ErrorCode.INVALID_REQUEST,
                                       f"{name} already connected; set delimited_text on first connection in a new task")
                if kind == "xlsx" and "xlsx_grid" in call.args:
                    sheets = meta.get("worksheets")
                    has_grid = any(key.startswith(_GRID_KEY) for key in meta["tables"])
                    complete = sheets and not meta["worksheet_list_limited"] and all("table" in s for s in sheets)
                    if has_grid != grid and (has_grid or not (complete or meta.get("grid_requested"))):
                        return _failed(ErrorCode.INVALID_REQUEST,
                                       f"{name} already connected; set xlsx_grid on first connection in a new task")
                return _connected(name, meta, reused=True)

        task = await self._tasks.get(call.scope_id, call.task_id) if self._tasks else None
        prepare = task and (task.capability_ref in VERSIONED_ANALYSIS or task.capability_ref == TRANSFORM_CAPABILITY)
        try:
            meta = await _sql_process({
                "path": str(path), "kind": "xlsx_grid" if grid else (f"{kind}_text" if as_text else kind),
                "name": str(call.args.get("name") or _default_table_name(path.stem)),
                "catalog": [asdict(_source(item)) | {"path": item["path"]} for item in sources.values()],
                "registration": {"table": source.table, "tables": source.tables} if source else None,
                **({"prepare": True} if prepare else {}),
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
        if expected and meta.get("sha256") != expected:
            return _failed(ErrorCode.FORBIDDEN, "the selected snapshot has changed")
        # An explicit grid fallback may yield only regular tables and an empty
        # sheet. Reuse that decision on retry, without rediscovering any sheet.
        if grid or (source and source.grid_requested):
            meta["grid_requested"] = True
        if call.args.get("logical_source"):
            meta["logical_source"] = call.args["logical_source"]
        if task and self._versions and self._dialogue:
            logical = meta.get("logical_source") or str(path)
            parts = self._versions.private_parts(logical)
            if parts and len(parts) >= 4:
                row = await self._dialogue.lookup("attachments", parts[2])
                if (row and row["ready"] and row["scope_id"] == task.scope_id and row["actor_id"] == task.actor_id
                        and (logical == row["logical"] or Path(logical).parent == Path(row["logical"]).parent)):
                    meta["connected_filename"] = row["name"]
        if review := meta.get("de_review"):
            if task and task.capability_ref in VERSIONED_ANALYSIS and DRIVER_QUESTION.search(analysis_request(task.goal, for_hints=True)[1]):
                mark_driver_candidates(review)
            review["join_candidates"] = join_candidates(sources.values(), review)
            if hints := comparison_hints(sources.values(), review):
                review["comparison_hints"] = hints
        name = meta["primary"]
        if staged is not None:
            staged.views[name] = meta
        else:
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

    async def _query(self, call: AuthorizedCall, *, query_pair=None) -> ToolResult:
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
        if "science" in call.args:
            if not versions or task.capability_ref not in VERSIONED_ANALYSIS:
                return _failed(ErrorCode.FORBIDDEN, "science requires a version-locked data analysis")
            try:
                validate_science(call.args["science"])
            except ValueError as exc:
                return _failed(ErrorCode.INVALID_REQUEST, str(exc))
            review_options["science"] = call.args["science"]
        stack_intent, stack_problem = None, None
        schema = None
        schema_problem = None
        if versions:
            review_options["quality_review"] = True
            try:
                schema = CsvOutputSchema.from_goal(task.goal)
            except AnalysisEvidenceError as exc:
                schema_problem = str(exc)
            if not (schema and schema.stack) and (stack_intent := stack_intent_id(task.goal)):
                try:
                    schema = resolve_stack(task.goal, await self._stack_sources(task, session.views.values()),
                                           output_columns=schema.columns if schema else None)
                except AnalysisEvidenceError as exc:
                    stack_problem = str(exc)
            if schema is not None and schema.stack is not None:
                review_options["stack_schema"] = schema.model_dump(mode="json")
        if query_pair is not None:
            review_options["query_pair"] = query_pair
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
            if message == _short(f"query failed: {exc}") and versions and "Binder Error:" in str(exc):
                return _failed(ErrorCode.TOOL_ERROR, _short(f"query failed: {exc}", 260)
                               + " Check data.connect columns and SQL aliases at this step. "
                               "Qualify ambiguous names and verify their meaning before retrying.")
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
        science = result.get("science")
        if "science" in call.args and (
            not science or science.get("spec") != call.args["science"] or capped
            or science.get("output_sha256") != hashlib.sha256(csv_bytes).hexdigest()
        ):
            return _failed(ErrorCode.TOOL_ERROR, "executor did not confirm the science request and output")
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
            if unchecked := result.get("join_unchecked_columns"):
                grain = grain | {"unchecked_columns": unchecked}
            evidence["join_grain"] = grain
        quality = {key: result[key] for key in ("data_quality", "stack_review", "join_coverage", "science") if key in result}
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
        export = _csv_delivery_note(result, schema, schema_problem or stack_problem) if full_csv else ""
        if science:
            export += f"Science {science['spec']['method']}: {science['input_rows']} input rows. "
            if science["spec"]["method"] == "distribution":
                export += ("Linear quantiles. outlier_n counts values beyond 1.5 IQR fences. Trim floor(n/10) "
                           "per tail for trimmed mean only. Singletons show counts only. Pointwise 95% mean t CIs "
                           "assume independent observations and normality or large samples. No CI for constants. ")
            if science["spec"]["method"] == "associations":
                export += ("Each period names a predictor. Compare target means for low (<= low_max), "
                           "middle and high (>= high_min). Check group sizes. Pearson tests linear "
                           "association only; inspect peaks or reversals even if r is small. ")
            if science["spec"]["method"] == "paired_window":
                export += ("Mean change is after minus before per subject, excluding the event day. "
                           "Only complete pairs per measure. Subject and event-day totals, mixed, repeated "
                           "and selected_from_repeats repeat globally; "
                           "candidates and incomplete are per direction and measure. Paired t intervals assume "
                           "independent subjects, blank for singletons or constants. Verify proxy validity. ")
            if science["spec"]["method"] == "stratified":
                if science["spec"].get("window"):
                    export += ("Window [start,end). Eligible = tracked active keys. Check unobserved_n outside "
                               "that denominator. Missing item rows count as nonuse only for complete tracking. "
                               "Review chronology_conflicts (use after last activity or activity unavailable) "
                               "and eligible_conflicts within the cohort. Test sensitivity to excluding them. "
                               "Check outcome timing separately. ")
                export += ("One row per exposure. Unknowns excluded, not controls. Raw difference = exposed minus "
                           "control mean. Compare overlap_gap and adjusted_gap on strata with both arms, weighted "
                           "by combined stratum size for adjustment. Pointwise Welch intervals assume independent "
                           "units and fixed weights. Blank for singletons or zero variance. No causal inference. ")
                if science["spec"].get("diagnostics"):
                    export += ("Repeated reach_gap_r: descriptive Pearson r of exposed counts vs adjusted gaps "
                               "across this query's fully observed, full-overlap flags only (n>=3, both varying). "
                               "Use a common exposure window. Do not pool batches. ")
                    if science["spec"].get("uptake") is not None:
                        export += ("Adverse scenario retains only negative stratum differences, sets positives "
                                   "to zero. A null-effect scenario gives zero. Neither is a confidence bound. ")
                if science["spec"].get("uptake") is not None:
                    export += ("Scenario only: assume the same uptake fraction per supported stratum and sum "
                               "switches times observed within-stratum gaps. State assumptions. Do not sum "
                               "overlapping exposures or interpret as forecast revenue. ")
            if science["spec"]["method"] == "group_test":
                export += ("H, df, kruskal_p and eta2_h=(H-df)/(N-groups) are global (repeated). "
                           "Dunn: positive z means higher pooled mean rank for A. Use holm_p for pairs. "
                           "Check independence and group shapes. Tests distributions, not means. ")
                if science["spec"].get("diagnostics"):
                    export += ("Cliff's delta is P(A>B) minus P(A<B). Welch 95% CIs for A-B means are pointwise, "
                               "separate from rank tests. Check skew in small samples. Blank if both constant. ")
            if science["spec"]["method"] == "correlations":
                export += ("Each unordered pair once. Holm p over all pairs separately by method. "
                           "Spearman p is approximate; use caution for small samples. ")
            if "covariance" in science:
                export += f"{science['covariance']} SE, t df={science['reference_df']}. "
                if "clusters" in science:
                    export += f"{science['clusters']} clusters; inference needs many independent clusters. "
                elif science["spec"].get("diagnostics"):
                    export += "HC1 assumes independent rows. "
                if "within_groups" in science:
                    export += f"Within {science['within_groups']} groups. "
                if science["spec"].get("diagnostics"):
                    export += ("VIF conditional on any fixed effects. RMSE, residual MAE and max leverage describe "
                               "the full fit. max_abs_coef_change deletes one row at a time, even with clustering. "
                               "Blank if a deletion loses rank. Adjusted associations alone cannot identify causes. ")
            if "train_rows" in science:
                export += f"Fit on {science['train_rows']} rows. "
                if not full_csv and ("period" not in columns or science["spec"].get("key") not in columns):
                    export += PREDICTION_CITATION + " "
                if science["includes_training"]:
                    export += "Output includes training rows; do not use as holdout metrics. "
                if science["spec"].get("weights"):
                    export += "Output is a weighted composite. "
                if science["spec"].get("probability_for") == science["spec"]["target"]:
                    export += "Probability uses each row's observed class. "
            export += "\n"
        scope = f"SQL inputs: {result['sql_scope']}\n" if result.get("sql_scope") else ""
        cadence = ("Calendar check: sampled dates have a fixed day interval but skip or repeat a month. "
                   "Check per entity. Use month keys for calendar lags and compare with snapshot lags.\n"
                   if result.get("calendar_drift") else "")
        ranges = ("NTILE range check: observed min/max may differ from assignment cutoffs. "
                  "If applying bands, replay assignments from the displayed rule and check inclusive/exclusive "
                  "edges, gaps, ties across bands and out-of-range values.\n" if result.get("tile_comparison") else "")
        ties = ("Order check: distinct rows share sort keys. Keep tied ranks. Add a stable final key "
                "for repeatable row positions.\n" if result.get("order_ties") else "")
        fields = {}
        if versions and task.capability_ref in VERSIONED_ANALYSIS and not (full_csv or capped) and total:
            intent = analysis_request(task.goal, for_hints=True)[1]
            if monthly_request(intent) and result.get("row_window"):
                cadence += ("Month check: this SQL uses row positions. Check one row per entity-month and "
                            "exact month distances. A gap can change the lead time. Recompute monthly "
                            "comparisons by calendar key if needed.\n")
            if DRIVER_QUESTION.search(intent) or event_window_request(intent) or OUTCOME_QUESTION.search(intent):
                fields = _comparison_limits(result)
            if predictive_question(intent):
                for issue in cohort_limits(result):
                    fields[issue] = set()
            if not science and result["series_numeric_columns"] and (SQL_GOAL_TAG.match(sql) or total == 1):
                if columns.count("period") != 1:
                    export += ("For report citations select the actual scope AS period. This result has no "
                               "unique period column. Requery before citing an individual number.\n")
                elif SQL_GOAL_TAG.match(sql) and re.search(r"\.\d{9,}", result["preview"]):
                    export += ("For readability keep exact calculations and ranks. Where appropriate add "
                               "rounded display columns in the final SELECT. Preserve small effects.\n")
        limits = sorted(fields)
        units = {s["index"]: s["unit"] for s in result.get("count_projections", ())}
        counts = [{"limit": kind, "index": index, "unit": units.get(index, "subjects")}
                  for kind in limits for index in sorted(fields[kind])]
        note = "Comparison limits: " + ",".join(limits) + "\n" if limits else ""
        if "discordance" in fields:
            export += "Check both rates on the same keys and report disagreements before choosing a definition.\n"
        if counts and not science:
            # Report positions only. Aliases can contain uncontrolled data.
            positions = sorted({c["index"] for c in counts})
            basis = ", ".join(f"{i}={units[i]}" for i in positions[:8])
            export += f"Count units (column index from 0): {basis}. Verify the subject key.\n"
        prefix = (f"query_ref: {json_ref.id}\n" + note + scope + export + _grain_summary(grain)
                   + _quality_summary(quality) + cadence + ranges + ties + _normalization_note(sql, session.views.values()))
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
                # Generated only after run_readonly accepted and executed this statement.
                # Keep the digest on the tool receipt, outside the submitted query JSON.
                "read_sql_sha256": hashlib.sha256(sql.encode()).hexdigest(),
                "columns": columns,
                "row_count": total,
                "row_count_capped": capped,
                **({"citation_rows": min(total, limit)} if bindable else {}),
                **({"citation_columns": [i for i, name in enumerate(columns, 1) if name != "period"
                                         and name in result["series_numeric_columns"] and columns.count(name) == 1]}
                   if bindable else {}),
                **({"citation_periods": periods} if periods else {}),
                **({"citation_blocked": blocked} if blocked else {}),
            } | ({"join_grain": grain} if grain else {}) | ({"full_csv": True} if full_csv else {})
            | ({"comparison_limits": limits, "comparison_counts": counts} if limits else {}) | quality,
            artifact_refs=[json_ref.id, csv_ref.id],
        )


class DataQueryConnector(DataConnector):
    """The query tool, sharing one session registry with the connect tool."""

    spec = DATA_QUERY

    def can_pair(self, lease: AttemptLease) -> bool:
        # The container accepts one action per request. TEMP views aren't visible to sibling cursors.
        session = self._sessions.get((lease.scope_id, lease.task_id, lease.attempt_id))
        return bool(session and session.views and not parser_image() and all(
            meta["kind"] in {"csv", "tsv", "parquet", "sqlite", "duckdb"} for meta in session.views.values()
        ))

    def __init__(self, connect: DataConnector) -> None:
        self._sessions = connect._sessions
        self._connect_locks = connect._connect_locks
        self._artifacts = connect._artifacts
        self._tasks = connect._tasks
        self._versions = connect._versions
        self._dialogue = connect._dialogue


class DataListConnector(DataConnector):
    """@@data.list@@: the data files this user's directories contain."""

    spec = DATA_LIST

    def __init__(self, connect: DataConnector) -> None:
        self._sessions = connect._sessions
        self._connect_locks = connect._connect_locks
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
                summary=f"No CSV, TSV, XLSX, Parquet, SQLite, DuckDB or .pgdump files{suffix} under: {where}",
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


def _comparison_limits(result: dict) -> dict[str, set[int]]:
    """Link review cues to the positions of their actual counts, never raw SQL or preview text."""
    coverage = result.get("join_coverage") or {}
    limits = {"join": set()} if coverage.get("many_to_many_nonblank_keys") else {}
    if result["row_count"] > 1024 or len(result["csv"]) > 1_000_000:
        return limits
    columns = result["columns"]
    science = result.get("science")
    shapes = {columns[s["index"]]: s for s in result.get("count_projections", ())}
    if science:
        if science["spec"]["method"] not in {"stratified", "paired_window"}:
            return limits
    elif not shapes:
        return limits
    numeric = set(result["series_numeric_columns"])
    indices = {name: i for i, name in enumerate(columns) if name in numeric and (science or name in shapes)}

    def mark(issue, *names):
        limits.setdefault(issue, set()).update(indices[name] for name in names)

    def comparable(*names):
        # A distinct-key count is not a denominator for a row count.
        return science or all(name in shapes and shapes[name]["unit"] != "distinct" for name in names)

    rows = csv.reader(io.StringIO(result["csv"], newline=""))
    try:
        header = next(rows, [])
        if header != columns or len(header) != len(set(header)):
            return limits
        for row in rows:
            if len(row) != len(header):
                continue
            counts = {name: int(row[i]) for name, i in indices.items() if re.fullmatch("[0-9]{1,18}", row[i])}
            # Optional aliases describe two mutually exclusive discrepancies on paired rows.
            # Count shapes and bounds cannot prove that the chosen keys or predicates are correct.
            pair = ("compared_n", "label_only", "event_only")
            if (all(k in counts and k in shapes and shapes[k]["unit"] == "rows" for k in pair)
                    and shapes["compared_n"]["kind"] == "total"
                    and all(shapes[k]["kind"] != "total" for k in pair[1:])
                    and 0 < counts["label_only"] + counts["event_only"] <= counts["compared_n"]):
                mark("discordance", *pair)
            eligible = counts.get("eligible", 0)
            if science and 0 < counts.get("eligible_conflicts", 0) <= eligible:
                mark("chronology", "eligible_conflicts")
            for name, shape in shapes.items():
                if not counts.get(name):
                    continue
                declared = (name == "eligible_conflicts" and counts[name] <= eligible
                            and comparable(name, "eligible"))
                if shape["kind"] == "dates" or (declared and shape["kind"] == "ordering"):
                    mark("chronology", name)
                elif shape["kind"] == "ordering":
                    mark("ordering", name)
                elif declared and shape["kind"] == "positive":
                    mark("subset", name)
            if counts.get("overlap_n", eligible) < eligible and comparable("eligible", "overlap_n"):
                mark("support", "eligible", "overlap_n")
            for name, denominator in (("unknown", "eligible"), ("unknown_activity_n", "roster_n"),
                                      ("unobserved_n", "active_n")):
                if 0 < counts.get(name, 0) <= counts.get(denominator, 0) and comparable(name, denominator):
                    mark("tracking", name)
            if ({"candidates", "paired_n", "incomplete"} <= counts.keys()
                    and comparable("candidates", "paired_n", "incomplete")):
                if counts["paired_n"] + counts["incomplete"] == counts["candidates"] and not counts["paired_n"]:
                    mark("pairs", "paired_n", "incomplete")
    except csv.Error:
        # The reader can reject a large text field. Do not use partial counts.
        return {"join": set()} if "join" in limits else {}
    return limits


def _grain_summary(review):
    if not review:
        return ""
    note = ""
    if columns := review.get("unchecked_columns"):
        names = json.dumps([name[:80] for name in columns[:4]], ensure_ascii=False)
        extra = f" (+{len(columns) - 4} more)" if len(columns) > 4 else ""
        note = f" Unchecked SUM outputs: {names}{extra}."
    if review["status"] == "suspected":
        findings = "; ".join(
            f'{row["table"]}.{json.dumps(row["column"][:120], ensure_ascii=False)} repeats from '
            f'{row["other_table"]} on {row["matched_keys"]} matched key(s), up to {row["max_matches"]} matches per key'
            for row in review["findings"]
        )
        return (f"JOIN grain review: possible repeated sum input. {findings}.{note} "
                "Verify grain; consider EXISTS for presence only, "
                "or aggregate first by business key if appropriate.\n")
    if review["status"] == "unknown":
        return f'JOIN grain review: unknown ({review["reason"]}); verify the join grain independently.{note}\n'
    return ""


def _normalization_note(sql: str, sources=()) -> str:
    if re.search(r"\bregexp_replace\s*\(", sql, flags=re.IGNORECASE) and _ASCII_CLEANUP_LITERAL.search(sql):
        return ("Identity review: an ASCII-only cleanup can merge unrelated non-Latin names or leave empty keys. "
                "Check original labels and corroborating keys in the leading groups before using the ranking.\n")
    if (re.search(r"\bgroup\s+by\b", sql, re.I) and re.search(r"\b(?:lower|trim)\s*\(", sql, re.I)
            and not re.search(r"\b(?:dara_label_key|regexp_replace|replace)\s*\(", sql, re.I)):
        identifiers = {token.casefold() for token in re.findall(r"\w+", sql)}
        risky = [c["column"] for source in sources for table in source.get("de_review", {}).get("tables", ())
                 for c in table.get("columns", ()) if c.get("label_collisions") and c["column"].casefold() in identifiers]
        if risky:
            return (f"Identity review: lower/trim leaves variants in {json.dumps(risky[:4], ensure_ascii=False)}. "
                    "If grouping entities, compare leading totals with dara_label_key on raw labels and corroborate "
                    "matches before deciding. Exact labels may be intentional.\n")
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


def _csv_delivery_note(result, schema: CsvOutputSchema | None, problem: str | None) -> str:
    """Give feedback on a candidate export without rejecting exploratory SQL or reading the CSV twice."""
    if schema and not problem:
        try:
            schema.verify_structure(result["columns"], result["capped"], result.get("stack_review"))
        except AnalysisEvidenceError as exc:
            problem = str(exc)
        profile = result.get("data_quality") or {}
        if not problem and schema.nonempty:
            if profile.get("scope") != "complete_result" or profile.get("rows") != result["row_count"]:
                return "CSV generated. Required values could not be prechecked. Verify before submitting.\n"
            for col in profile["columns"]:
                if col["name"] in schema.nonempty and (col["null"] or col["blank"]):
                    problem = f"Missing values in required column {col['name']!r}. Check the source and calculation."
                    break
    if problem:
        return f"CSV not suitable for final delivery. {problem[:400]}\n"
    return ("Full CSV generated. For a single CSV, if correct, use this query_ref as the "
            "sole submit_result.evidence entry and the Markdown write ID as artifacts.analysis.\n")


def _quality_summary(quality):
    lines = []
    if review := quality.get("stack_review"):
        detail = (f"source row counts {json.dumps(review['source_rows'], ensure_ascii=False)}"
                  if review["status"] == "matched" else review["reason"])
        lines.append(f"Declared CSV stack: {review['status']} ({detail}).")
        if review["status"] != "matched":
            lines.append("Keep source identity, legitimate repeats and missing values. Use only declared conversions.")
    if profile := quality.get("data_quality"):
        checks = [item for item in profile.get("identity", ()) if item["status"] != "observed" or item["distinct_sum"]]
        if any(check["status"] == "ambiguous" for check in checks):
            lines.append("Identity conflict: confirm the counting unit before interpreting sums.")
        for check in checks:
            names = json.dumps([name[:64] for name in check["output_columns"]], ensure_ascii=False)
            lines.append(f"Identity review {names}, candidate {check['table']}.{check['key']!r}: "
                         f"{check['rows']} filtered rows, {check['keys']} keys, repeated={check['repeated_keys']}, "
                         f"keys with conflicting values={check['conflicting_keys']}, rows missing keys={check['missing_keys']}, "
                         f"missing values={check['missing_values']}, duplicate contributing rows={check['duplicate_rows']}, "
                         f"values shared across keys={check['shared_values']}.")
        if checks:
            lines.append("Check the requested unit against source evidence. GROUP BY the proposed key with COUNT(*), "
                         "COUNT(value), MIN(value), MAX(value). Distinguish imports from detail rows. "
                         "SUM(DISTINCT value) merges equal amounts across IDs. If unresolved, state the row total "
                         "separately and ask which records count once.")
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
                           + (f", missing breakdown (NULL={side['null_key_rows']}, blank={side['blank_key_rows']})"
                              if side.get("blank_key_rows") else "")
                           for side in coverage["sides"])
        lines.append(f"Pre-join keys: {counts}. Matching keys may identify different entities.")
        if any(side.get("matched_blank_rows") for side in coverage["sides"]):
            detail = "; ".join(f"{side['table']} blank matches={side['matched_blank_rows']}, "
                               f"nonblank matches={side['matched_nonblank_rows']}/{side['rows']}"
                               for side in coverage["sides"])
            lines.append(f"Matched input rows before fanout: {detail}. Blank matches do not establish identity.")
        if many := coverage.get("many_to_many_nonblank_keys"):
            lines.append(f"Many-to-many nonblank keys={many}. Check the intended grain before aggregating.")
        for mapping in coverage.get("identity_mappings", ()):
            if mapping["missing_keys"] or mapping["conflicting_keys"] or mapping["extra_matched_keys"]:
                lines.append(f"Candidate {mapping['table']}.{mapping['column']!r}, {mapping['matched_keys']} matched "
                             f"nonblank keys: missing ID={mapping['missing_keys']}, conflicting IDs={mapping['conflicting_keys']}, "
                             f"extra keys sharing one ID={mapping['extra_matched_keys']}. "
                             "Before summing, verify the mapping from source key to business ID and the value per ID.")
        for metric in coverage.get("sum_inputs", ()):
            if not (metric["null_rows"] or metric["extra_terms"] or metric["dropped_nonnull"]):
                continue
            outputs = json.dumps([name[:64] for name in metric["output_columns"]], ensure_ascii=False)
            zeros = metric["zero_rows"] if metric["zero_rows"] is not None else "unchecked"
            lines.append(f"SUM {outputs}, all groups: {metric['kept_rows']} filtered rows "
                         f"before fanout (NULL={metric['null_rows']}, zero={zeros}), "
                         f"{metric['dropped_nonnull']} non-null rows excluded by join, "
                         f"{metric['extra_terms']} extra non-null terms.")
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
    tokens = duckdb.tokenize(sql)
    for i, (offset, kind) in enumerate(tokens):
        if kind == duckdb.token_type.string_const:
            literal = _STRING_LITERAL.match(encoded, offset)
            # A complete escape-string separator contains only whitespace, never a path.
            if literal and re.fullmatch(rb"[eE]'(?:\\[nrt])+'", literal[0]):
                continue
            if literal and _PATH_LITERAL.search(literal[0]):
                # A spaced slash can separate chart labels. Only recognize it
                # between concatenations or inside a simple CASE result.
                previous = encoded[tokens[i - 1][0]:offset].strip().lower() if i else b""
                if (literal[0] == b"' / '" and previous == b"||" and i + 1 < len(tokens)
                        and encoded.startswith(b"||", tokens[i + 1][0])):
                    continue
                if (previous in (b"then", b"else") and tokens[i - 1][1] == duckdb.token_type.keyword
                        and re.fullmatch(r"'[\w-]+(?: [\w-]+)* / [\w-]+(?: [\w-]+)*'", literal[0].decode())):
                    continue
                # An escaped decimal point in a numeric pattern is not a path separator.
                # Only accept the pattern argument of regexp_extract(column, pattern).
                if (i >= 4 and tokens[i - 2][1] == duckdb.token_type.identifier
                        and encoded[tokens[i - 4][0]:tokens[i - 3][0]].strip().lower() == b"regexp_extract"
                        and encoded[tokens[i - 3][0]:tokens[i - 3][0] + 1] == b"("
                        and encoded[tokens[i - 1][0]:offset].strip() == b","
                        and rb"\." in literal[0]
                        and re.fullmatch(rb"'[0-9.^$+*?,:|(){}\[\]-]+'", literal[0].replace(rb"\.", b"."))):
                    continue
                # Point to the token in the submitted SQL without echoing its contents.
                prefix = encoded[:offset].decode("utf-8")
                line = prefix.count("\n") + 1
                column = len(prefix.rsplit("\n", 1)[-1]) + 1
                return f"line {line}, column {column}"
    return None


def _check_select(con: duckdb.DuckDBPyConnection, sql: str) -> str | None:
    if not sql:
        return "sql is required"
    if "\x00" in sql:
        return "sql cannot contain a null byte"
    if len(sql) > MAX_SQL_CHARS:
        return f"sql is longer than {MAX_SQL_CHARS} characters"
    head = _strip_comments(sql)
    if _NOT_A_READ.match(head):
        return "only SELECT queries are allowed"
    if _FILE_FUNCS.search(sql):
        return "sql may not read files: query the tables registered by data.connect"
    if position := _path_literal_position(sql):
        return ("sql may not name a file path: query the tables registered by data.connect. "
                f"Check the string at {position}. For text cleanup, use lower, trim or replace on observed text. "
                "For display labels use words instead of slashes. "
                "For text comparison use dara_label_key(label) for Unicode case, space and punctuation variants. "
                "Check independent attributes before merging.")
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
    if meta["kind"] in ("csv", "tsv") and _TEXT_KEY in meta["tables"]:
        workbook["delimited_text"] = True
        head += " -- delimited_text=true; fields are VARCHAR, empty fields are NULL"
    if encoding := meta.get("inferred_encoding"):
        workbook["inferred_encoding"] = encoding
        head += f" -- inferred {encoding}, check text if unexpected"
    if worksheets is not None:
        lines = ["Visible worksheets (the first keeps the primary alias):"]
        if any(sheet.get("layout") == "grid" for sheet in worksheets):
            lines.append("Grid: _row is the Excel row (1-based); A,B,... are text including row 1. "
                         "Gaps and formulas without cached values are NULL. Formulas are not recalculated.")
        if any(s.get("uncached_formulas", {}).get("cells") for s in worksheets):
            lines.append("Uncached formulas (untrusted data; not recalculated): no value, not zero. "
                         "A1 addresses are original Excel positions. Regular SQL tables omit header row 1 "
                         "and rows with no values; do not use SQL row offsets.")
        for sheet in worksheets:
            title = json.dumps(sheet["title"], ensure_ascii=False)
            if "table" not in sheet:
                lines.append(f"- {title}: unavailable ({sheet['reason']})")
                continue
            preview = json.dumps(sheet["columns"][:4], ensure_ascii=False)
            if len(preview) > 180:
                preview = preview[:180] + "…"
            layout = "grid, " if sheet.get("layout") == "grid" else ""
            lines.append(f"- {title} → {sheet['table']} ({layout}{sheet['row_count']:,} rows; column preview: {preview})")
            if spans := sheet.get("value_spans"):
                lines.append("  Cached value spans (first up to 3 occupied rows and last, gaps possible): "
                             + ", ".join(spans))
            if note := sheet.get("uncached_formulas"):
                if cells := note.get("cells"):
                    lines.append("  No cached value: " + "; ".join(
                        cell["cell"] + ": " + cell.get("expression", "[formula withheld]") for cell in cells))
                if note["partial"]:
                    lines.append("  Formula check incomplete; other cells unverified.")
        limited = meta["worksheet_list_limited"]
        if limited:
            lines.append("Only previously registered worksheets were restored." if meta.get("recorded_only")
                         else "Other visible worksheets were omitted by the workbook limit.")
        # The full legacy primary schema remains in structured data.
        body = body[:1200] + (" [column preview truncated]" if len(body) > 1200 else "")
        body += "\n" + "\n".join(lines)
        workbook = {"worksheets": worksheets, "worksheet_list_limited": limited}
    elif meta["kind"] in ("duckdb", "sqlite", "pgdump") and meta.get("de_review"):
        body += "\nDatabase tables (original name → SQL alias): " + json.dumps(meta["tables"], ensure_ascii=False)
    elif len(tables) > 1:
        body += f"\nAlso registered from this file: {', '.join(t for t in tables if t != meta['primary'])}"
        extra = meta.get("extra_schema", "")
        if extra and len(head) + len(body) + len(extra) + 16 <= INLINE_CHARS:
            body += extra
    if not reused and (scope := meta.get("list_scope")) and len(head) + len(body) + len(scope) + 16 <= INLINE_CHARS:
        body += scope
    if review := meta.get("de_review"):
        workbook["de_review"] = review
        body += "\n" + preparation_summary(review)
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
            **({"connected_filename": meta["connected_filename"]} if meta.get("connected_filename") else {}),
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
