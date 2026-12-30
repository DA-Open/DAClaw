"""Internal contracts for immutable transformations and their version events."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..contracts import Event, EventType, canonical_json
from .analysis_types import VERSION_SOURCE

TRANSFORM_CAPABILITY = "data_transform@1"
RERUN_CAPABILITY = "data_transform_rerun@1"
FIXED_JOB_CAPABILITY = "device_column_counts@1"
ORDER_REFUND_CAPABILITY = "order_refund_reconciliation@1"
TRANSFORM_CAPABILITIES = frozenset((TRANSFORM_CAPABILITY, RERUN_CAPABILITY, FIXED_JOB_CAPABILITY, ORDER_REFUND_CAPABILITY))
FOREGROUND_TRANSFORMS = frozenset((TRANSFORM_CAPABILITY, FIXED_JOB_CAPABILITY, ORDER_REFUND_CAPABILITY))
TRANSFORM_TOOL = "de.run_pipeline"
FAILURE_SOURCE = "harness:transform-failure"
PREPARE_SOURCE = "harness:transform-prepare"
NAME = r"^[a-z][a-z0-9_]{0,47}$"
DUCKDB_VERSION = "1.5.6"
PYARROW_VERSION = "23.0.1"
ENGINE = f"duckdb-{DUCKDB_VERSION}/pyarrow-{PYARROW_VERSION}"


class TransformArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: dict[str, str] = Field(min_length=1, max_length=12)
    models: list[TransformModel] = Field(min_length=1, max_length=16)
    output_model: str = Field(pattern=NAME)
    worksheets: dict[str, str] = Field(default_factory=dict, max_length=12, exclude_if=lambda value: not value)
    database_tables: dict[str, str] = Field(default_factory=dict, max_length=12, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def validate_source_selections(self):
        if any(alias not in self.sources or not title or len(title) > 128
               for alias, title in self.worksheets.items()):
            raise ValueError("worksheets must map declared source aliases to exact nonempty worksheet titles")
        if self.worksheets.keys() & self.database_tables.keys() or any(
            alias not in self.sources or not table or len(table) > 512 for alias, table in self.database_tables.items()
        ):
            raise ValueError("database_tables must map distinct source aliases to exact database table names")
        return self

    def check_bindings(self, inputs):
        selections = {}
        for alias, item in inputs.items():
            path = Path(item["path"])
            suffix = path.suffix.lower()
            if alias in self.worksheets and suffix != ".xlsx":
                raise ValueError("worksheet selection requires a registered XLSX input")
            if alias in self.database_tables and suffix not in (".sqlite", ".sqlite3", ".duckdb", ".ddb", ".pgdump"):
                raise ValueError("database table selection requires a registered SQLite or DuckDB input")
            selected = self.worksheets.get(alias) or self.database_tables.get(alias)
            seen = selections.setdefault(path, set())
            if seen and (selected is None or None in seen or selected in seen):
                raise ValueError("a repeated input must name a different explicit worksheet or table for each alias")
            seen.add(selected)


class TransformModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=NAME)
    layer: str = Field(pattern=r"^(stg|int|fct)$")
    sql: str = Field(min_length=1, max_length=24_000)
    parameters: dict[str, str | int | float | bool | None] = Field(default_factory=dict, max_length=40)


def key(value) -> str:
    return sha256(canonical_json(value).encode()).hexdigest()


def chain_identity(scope_id, logical_path):
    return "sub_" + key([RERUN_CAPABILITY, scope_id, logical_path])[:32]


def version_vector(versions: dict[str, Event]) -> dict:
    return {
        path: {"revision": event.seq, "path": event.payload["version_path"], "sha256": event.payload["sha256"]}
        for path, event in versions.items()
    }


def lineage_for(scope_id, logical_path, pipeline_version, input_versions, chain_id=None):
    return {
        "run_key": key([scope_id, chain_identity(scope_id, logical_path), pipeline_version, input_versions]),
        "pipeline_version": pipeline_version,
        "chain_id": chain_id,
        "input_versions": input_versions,
    }


def event_for(scope_id, logical_path, output, lineage, task_id, now):
    return Event(
        scope_id=scope_id, type=EventType.EXTERNAL, source=VERSION_SOURCE, subject_ref=logical_path,
        task_id=task_id, source_event_id=lineage["run_key"], occurred_at=now, received_at=now,
        payload={"kind": "source_changed", "path": logical_path, "version_path": output["path"],
                 "sha256": output["sha256"], "size_bytes": output["size_bytes"],
                 "initial": False, "lineage": lineage},
    )


def failed_event(scope_id, logical_path, lineage, task_id, error, now):
    return Event(
        scope_id=scope_id, type=EventType.EXTERNAL, source=FAILURE_SOURCE, subject_ref=logical_path,
        task_id=task_id, source_event_id=f"{lineage['run_key']}:{task_id}", occurred_at=now, received_at=now,
        payload={"logical_path": logical_path, **lineage, "error_code": str(error.code)},
    )


def version_matches(expected, actual):
    return len(expected) == len(actual) and expected == version_vector(actual)


def with_registered_chain(event, subscriptions):
    lineage = event.payload.get("lineage")
    if not lineage or lineage.get("chain_id"):
        return event
    chain = chain_identity(event.scope_id, event.subject_ref)
    if chain not in subscriptions:
        return event
    return event.model_copy(update={"payload": event.payload | {"lineage": lineage | {"chain_id": chain}}})


def dependency_paths(versions):
    return {source for event in versions.values() for lineage in (event.payload.get("lineage") or {},)
            if lineage.get("chain_id") for source in lineage["input_versions"]}


def watch_covered(versions):
    """Compare registered chains with the recursive input revisions selected under lock."""
    for event in versions.values():
        lineage = event.payload.get("lineage")
        if lineage and lineage.get("chain_id"):
            expected = lineage["input_versions"]
            if not expected or not version_matches(expected, {p: versions[p] for p in expected if p in versions}):
                return False
    return True


@dataclass(frozen=True)
class TransformCommit:
    event: Event
    allowed: bool
    project_source: dict | None = None
    authorization_deadline: datetime | None = None


@dataclass(frozen=True)
class WatchCommit:
    paths: tuple[str, ...]
    input_revisions: dict[str, int]
    allowed: bool


def normalized_path(path) -> str:
    return str(Path(path).expanduser().resolve())
