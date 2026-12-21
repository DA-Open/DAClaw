"""Deterministic data cards over the task's authorized data sources."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import duckdb

from ...contracts import ArtifactInput, AuthorizedCall, ErrorCode, ToolResult, ToolSpec, ToolStatus, canonical_json
from ...interfaces import ArtifactStore
from ..local_process import LocalProcessTerminated, read_local_request, run_local_module
from ..parse_client import ParserContainerOOM, parser_image, run_parser
from .data import MAX_SOURCE_BYTES, ReadonlySource, _restricted_connection, _SUFFIXES, file_digest, open_readonly, register_source
from .files import _Base, _failed

PROFILE_TIMEOUT_SECONDS = 30
WORKBOOK_PROFILE_SUFFIXES = frozenset({".xlsx", ".xlsm", ".xls"})
WORKSHEET_VISIBILITY = "visible_only_v1"
_MAX_XLSX_PROFILE_COLUMNS = 256
_MAX_XLSX_PROFILE_HEADER_BYTES = 24 * 1024
DATA_PROFILE = ToolSpec(
    name="data.profile",
    description=(
        "Compute data-card statistics and quality findings for an authorized local dataset. "
        "For Excel workbooks the visible worksheet list gives the exact titles for de.run_pipeline. "
        "To run SQL afterward, connect the file separately with data.connect."
    ),
    input_schema={
        "type": "object",
        "properties": {"path": {"type": "string", "minLength": 1}},
        "required": ["path"],
        "additionalProperties": False,
    },
    read_only=True,
    side_effects=False,
    idempotent=True,
)


class DataProfileConnector(_Base):
    spec = DATA_PROFILE

    def __init__(self, artifacts: ArtifactStore):
        self._artifacts = artifacts

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        try:
            profile, source_sha256 = await _run_profile(call)
        except ParserContainerOOM as exc:
            return _failed(ErrorCode.PARSER_OOM, str(exc))
        except duckdb.OutOfMemoryException as exc:
            return _failed(ErrorCode.LIMITS_EXCEEDED, str(exc))
        except LocalProcessTerminated as exc:
            return _failed(ErrorCode.TOOL_ERROR, str(exc))
        except TimeoutError:
            code = ErrorCode.DEADLINE_EXCEEDED if parser_image() else ErrorCode.TOOL_ERROR
            return _failed(code, f"data profile exceeded {PROFILE_TIMEOUT_SECONDS:g} seconds")
        except (FileNotFoundError, PermissionError):
            if not call.expected_source_sha256:
                raise
            return _failed(ErrorCode.FORBIDDEN, "the selected snapshot is unavailable")
        except ValueError as exc:
            return _failed(ErrorCode.INVALID_REQUEST, str(exc))
        data = {"action_id": call.action_id, "profile": profile}
        if source_sha256:
            data["source_sha256"] = source_sha256
        text = canonical_json(data)
        if len(text) <= 4000:
            return ToolResult(status=ToolStatus.SUCCEEDED, data=data, summary=text)
        ref = await self._artifacts.put(ArtifactInput(
            scope_id=call.scope_id, task_id=call.task_id, name=f"data-result-{call.action_id}",
            media_type="application/json", content=text.encode("utf-8"),
            source_refs=[f"file:{call.args['path']}", f"action:{call.action_id}"],
        ))
        return ToolResult(
            status=ToolStatus.SUCCEEDED,
            data=data,
            artifact_refs=[ref.id],
            summary=canonical_json({
                "action_id": call.action_id,
                "data_ref": ref.id,
                "detail": "Read the complete result with artifacts.read before writing the card.",
            } | ({"worksheets": profile["worksheets"], "worksheet_list_limited": profile["worksheet_list_limited"]}
                 if profile.get("worksheet_visibility") == WORKSHEET_VISIBILITY else {})),
        )

    async def replay(self, call: AuthorizedCall) -> dict:
        current, _ = await _run_profile(call)
        return current


async def _run_profile(call):
    path = Path(call.args["path"])
    expected = call.expected_source_sha256
    if not parser_image():
        if not expected:
            return await _profile_dataset(path), None
        before = path.stat()
        if before.st_size > MAX_SOURCE_BYTES or await asyncio.to_thread(file_digest, path) != expected:
            raise PermissionError("the selected snapshot has changed")
        profile = await _profile_dataset(path)
        after = path.stat()
        if (not os.path.samestat(before, after) or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
            raise PermissionError("the selected snapshot changed during profiling")
        return profile, None
    result = await run_parser("profile", {"path": str(path.resolve())}, call, timeout=PROFILE_TIMEOUT_SECONDS)
    if "memory_limit" in result:
        raise duckdb.OutOfMemoryException(result["memory_limit"])
    if "invalid" in result:
        raise ValueError(result["invalid"])
    if expected and result["source_sha256"] != expected:
        raise PermissionError("the selected snapshot has changed")
    return result["result"], result["source_sha256"]


async def _profile_dataset(path: Path) -> dict:
    return await run_local_module(
        "harness.tools.connectors.data_profile", {"path": str(path.resolve())},
        timeout=PROFILE_TIMEOUT_SECONDS, prefix="daraos-profile-",
    )


async def _profile_file(path: Path) -> dict:
    from agent.data_agent.engine import DataEngine, _SQLITE_SUFFIXES

    if path.suffix.lower() in WORKBOOK_PROFILE_SUFFIXES:
        return _profile_workbook(path)
    if path.suffix.lower() in _SQLITE_SUFFIXES | {".txt", ".pq"}:
        return _profile_legacy_file(path)

    kind = _SUFFIXES.get(path.suffix.lower())
    if kind is None:
        raise ValueError(f"unsupported file type {path.suffix!r}")
    meta = register_source(path, kind, path.stem, [], None)
    source = ReadonlySource(path, kind, meta["primary"], meta["tables"])
    with open_readonly([source], digests={str(path): meta["sha256"]}) as connection:
        return _statistics(DataEngine(restore_sources=False, connection=connection), source.tables)


def _profile_legacy_file(path: Path) -> dict:
    from agent.data_agent.engine import DataEngine

    engine = DataEngine(restore_sources=False)
    try:
        engine.con.execute("SET memory_limit='512MB'")
        engine.con.execute("SET threads=2")
        path = path.resolve(strict=True)
        if path.stat().st_size > MAX_SOURCE_BYTES:
            raise ValueError(f"file is larger than {MAX_SOURCE_BYTES} bytes")
        source = engine.connect_source(str(path), persist=False)
        engine.con.execute("SET allowed_paths = ?", [[str(path)]])
        engine.con.execute("SET enable_external_access=false")
        engine.con.execute("SET lock_configuration=true")
        return _statistics(engine, {table: table for table in source["tables"]})
    finally:
        engine.con.close()


def _profile_workbook(path):
    from agent.data_agent.engine import DataEngine
    from ..workbook import excel_tables

    with _restricted_connection([path]) as con:
        sheets, limited = excel_tables(path, allow_unavailable_primary=True)
        views, worksheets = {}, []
        remaining_columns = _MAX_XLSX_PROFILE_COLUMNS
        remaining_headers = _MAX_XLSX_PROFILE_HEADER_BYTES
        for title, table in sheets.items():
            if isinstance(table, str):
                worksheets.append({"title": title, "unavailable": table})
                continue
            info = {"title": title, "row_count": table.num_rows, "column_count": table.num_columns,
                    "columns": [name[:96] for name in table.column_names[:4]]}
            header_bytes = sum(len(name.encode("utf-8")) for name in table.column_names)
            if table.num_columns > remaining_columns or header_bytes > remaining_headers:
                worksheets.append(info | {"profile_skipped": "worksheet exceeds the statistics budget"})
                continue
            view = f"worksheet_{len(views)}"
            con.register(view, table)
            views[title] = view
            worksheets.append(info)
            remaining_columns -= table.num_columns
            remaining_headers -= header_bytes
        profile = _statistics(DataEngine(restore_sources=False, connection=con), views, top_value_chars=240)
    return profile | {"worksheet_visibility": WORKSHEET_VISIBILITY,
                      "worksheets": worksheets, "worksheet_list_limited": limited}


def _statistics(engine, views: dict[str, str], *, top_value_chars: int | None = None) -> dict:
    if len(views) > 64:
        raise ValueError("data.profile supports at most 64 tables per source")
    tables, findings = [], []
    for table, view in sorted(views.items()):
        profile = engine.profile_table(view, sample_rows=0)
        quoted_view = '"' + view.replace('"', '""') + '"'
        if len(profile["columns"]) > 512:
            raise ValueError("data.profile supports at most 512 columns per table")
        profile["table"] = table
        profile.pop("sample_rows")
        row_count = profile["row_count"]
        profile["primary_key_candidates"] = []
        for name, stat in profile["column_stats"].items():
            stat.pop("semantic", None)
            if stat["null_count"] is None or stat["distinct_count"] is None:
                raise ValueError(f"could not compute statistics for {table}.{name}")
            stat["null_rate"] = stat["null_count"] / row_count if row_count else 0
            stat["unique_rate"] = stat["distinct_count"] / row_count if row_count else 0
            quoted = '"' + name.replace('"', '""') + '"'
            values = engine.run_query(
                f"SELECT {quoted} AS value, COUNT(*) AS count FROM {quoted_view} GROUP BY 1 "
                'ORDER BY count DESC, CAST(value AS VARCHAR) NULLS LAST LIMIT 5',
                max_rows=5,
            ).rows
            if top_value_chars is not None:
                values = [[value[:top_value_chars] + "…" if isinstance(value, str) and len(value) > top_value_chars
                           else value, count] for value, count in values]
            stat["top_values"] = values
            if row_count and stat["null_count"] == 0 and stat["distinct_count"] == row_count:
                profile["primary_key_candidates"].append(name)
            if stat["null_count"]:
                findings.append({"kind": "null_values", "table": table, "column": name, "impact": 1, "urgency": 0})
            if name.lower() in ("id", f"{table.lower()}_id") and stat["distinct_count"] < row_count - stat["null_count"]:
                findings.append({
                    "kind": "duplicate_key_candidate", "table": table, "column": name, "impact": 2, "urgency": 1,
                })
        if row_count == 0:
            findings.append({"kind": "empty_table", "table": table, "column": "", "impact": 2, "urgency": 1})
        tables.append(profile)
    return {"tables": tables, "findings": findings}


def isolated_profile():
    request = read_local_request()
    try:
        reply = {"result": asyncio.run(_profile_file(Path(request["path"])))}
    except (MemoryError, duckdb.OutOfMemoryException):
        reply = {"memory_limit": "profile engine exhausted its memory allowance"}
    except (ValueError, OSError, duckdb.Error) as exc:
        reply = {"invalid": str(exc)}
    print(canonical_json(reply))


if __name__ == "__main__":
    request = read_local_request()
    print(canonical_json(asyncio.run(_profile_file(Path(request["path"])))))
