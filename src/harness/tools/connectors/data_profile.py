"""Deterministic data cards over the task's authorized data sources."""

from __future__ import annotations

import asyncio
from pathlib import Path

from ...contracts import ArtifactInput, AuthorizedCall, ErrorCode, ToolResult, ToolSpec, ToolStatus, canonical_json
from ...interfaces import ArtifactStore
from ..local_process import read_local_request, run_local_module
from .data import MAX_SOURCE_BYTES, ReadonlySource, _SUFFIXES, open_readonly, register_source
from .files import _Base, _failed

PROFILE_TIMEOUT_SECONDS = 30
DATA_PROFILE = ToolSpec(
    name="data.profile",
    description=(
        "Compute data-card statistics and quality findings for an authorized local dataset. "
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
            profile = await _profile_dataset(Path(call.args["path"]))
        except TimeoutError:
            return _failed(ErrorCode.TOOL_ERROR, f"data profile exceeded {PROFILE_TIMEOUT_SECONDS:g} seconds")
        except ValueError as exc:
            return _failed(ErrorCode.INVALID_REQUEST, str(exc))
        data = {"action_id": call.action_id, "profile": profile}
        text = canonical_json(data)
        if len(text) <= 4000:
            return ToolResult(status=ToolStatus.SUCCEEDED, data=data, summary=text)
        ref = await self._artifacts.put(ArtifactInput(
            scope_id=call.scope_id, task_id=call.task_id, name=f"data-result-{call.action_id}",
            media_type="application/json", content=text.encode("utf-8"),
        ))
        return ToolResult(
            status=ToolStatus.SUCCEEDED,
            data=data,
            artifact_refs=[ref.id],
            summary=canonical_json({
                "action_id": call.action_id,
                "data_ref": ref.id,
                "detail": "Read the complete result with artifacts.read before writing the card.",
            }),
        )

    async def replay(self, call: AuthorizedCall) -> dict:
        return await _profile_dataset(Path(call.args["path"]))


async def _profile_dataset(path: Path) -> dict:
    return await run_local_module(
        "harness.tools.connectors.data_profile", {"path": str(path.resolve())},
        timeout=PROFILE_TIMEOUT_SECONDS, prefix="daraos-profile-",
    )


async def _profile_file(path: Path) -> dict:
    from agent.data_agent.engine import DataEngine, _EXCEL_SUFFIXES, _SQLITE_SUFFIXES

    if path.suffix.lower() in _EXCEL_SUFFIXES | _SQLITE_SUFFIXES | {".txt", ".pq"}:
        return _profile_legacy_file(path)

    kind = _SUFFIXES.get(path.suffix.lower())
    if kind is None:
        raise ValueError(f"unsupported file type {path.suffix!r}")
    meta = register_source(path, kind, path.stem, [], None)
    source = ReadonlySource(path, kind, meta["primary"], meta["tables"])
    with open_readonly([source]) as connection:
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


def _statistics(engine, views: dict[str, str]) -> dict:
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
            stat["top_values"] = engine.run_query(
                f"SELECT {quoted} AS value, COUNT(*) AS count FROM {quoted_view} GROUP BY 1 "
                'ORDER BY count DESC, CAST(value AS VARCHAR) NULLS LAST LIMIT 5',
                max_rows=5,
            ).rows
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


if __name__ == "__main__":
    request = read_local_request()
    print(canonical_json(asyncio.run(_profile_file(Path(request["path"])))))
