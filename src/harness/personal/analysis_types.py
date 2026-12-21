"""Types for analysis watch: the source event, the baseline body, the recompute."""
from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import Field, model_serializer

from ..contracts import _Model

VERSION_SOURCE = "dataset_versions"
ANSWER_CHARS = 2000


class SourceChangedEvent(_Model):
    """A changed file identified by its stable path, optionally with managed immutable bytes."""

    kind: Literal["source_changed"] = "source_changed"
    path: str = Field(min_length=1)
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=0)
    version_path: str | None = None
    initial: bool = False
    foreground_upload: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    parser_fingerprint: str | None = Field(default=None, max_length=80, exclude_if=lambda value: value is None)


class AnalysisWatch(_Model):
    """What to watch on a baseline: one row, one column, one threshold."""

    query_index: int = Field(ge=0)
    column: str = Field(min_length=1)
    min_relative_change: float = Field(gt=0)


class BaselineSource(_Model):
    path: str
    sha256: str
    size_bytes: int
    kind: str
    table: str
    tables: dict[str, str]
    row_count: int


class ArchivedOutput(_Model):
    query_ref: str
    columns: list[str]
    row_count: int
    row_count_capped: bool = False
    values: list[list[Any]] = Field(default_factory=list)
    numeric_columns: list[str] | None = None


class BaselineQuery(ArchivedOutput):
    sql: str


class ScienceOutput(ArchivedOutput):
    """The SQL in the original receipt produced inputs, not these cells."""

    method: str
    source_versions: list[str]


class WatchCandidate(_Model):
    query_index: int
    sql: str
    monitorable: bool
    numeric_columns: list[str]


def _finite_numeric(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def watch_candidates(queries: list[BaselineQuery]) -> list[WatchCandidate]:
    """List each query with the independently watchable scalars it contains."""
    choices = []
    for index, query in enumerate(queries):
        columns = []
        if query.row_count == 1 and not query.row_count_capped and len(query.values) == 1:
            # Older evidence stores only CSV cells. New evidence also records the numeric types.
            declared = query.numeric_columns if query.numeric_columns is not None else query.columns
            columns = [name for name, value in zip(query.columns, query.values[0])
                       if name in declared and query.columns.count(name) == 1 and _finite_numeric(value)]
        choices.append(WatchCandidate(query_index=index, sql=query.sql, monitorable=bool(columns), numeric_columns=columns))
    return choices


class BaselineBody(_Model):
    """A data answer that can be rechecked: who asked, on which bytes, how."""

    task_id: str
    actor_id: str
    conversation_id: str | None = None
    question: str
    sources: list[BaselineSource]
    queries: list[BaselineQuery]
    science_outputs: list[ScienceOutput] = Field(default_factory=list, exclude_if=lambda outputs: not outputs)
    answer: str = ""
    chart_refs: list[str] = Field(default_factory=list)
    report_ref: str | None = None
    memory_refs: list[str] = Field(default_factory=list)

    @property
    def archived_queries(self) -> list[ArchivedOutput]:
        return [*self.queries, *self.science_outputs]

    def watch_context(self) -> dict:
        # A mixed answer can quote the fitted values. Only the SQL results are replayed.
        excluded = {"science_outputs", "answer", "chart_refs", "report_ref", "memory_refs"} if self.science_outputs else set()
        return self.model_dump(mode="json", exclude=excluded)

    @model_serializer(mode="wrap")
    def preserve_legacy_shape(self, serialize):
        body = serialize(self)
        for field in ("chart_refs", "report_ref", "memory_refs"):
            if field not in self.model_fields_set:
                body.pop(field, None)
        return body


class RecomputeQuery(_Model):
    query_index: int
    query_ref: str
    old_values: list[list[Any]]
    new_values: list[list[Any]]
    row_count: int


class RecomputeThreshold(_Model):
    query_index: int
    column: str
    old: float | None = None
    new: float | None = None
    delta: float | None = None
    relative_change: float | None = None
    exceeds_threshold: bool = False


class RecomputeResult(_Model):
    new_sha256: str
    queries: list[RecomputeQuery] = Field(default_factory=list)
    threshold: RecomputeThreshold | None = None
    error: str = ""


__all__ = [
    "AnalysisWatch",
    "BaselineBody",
    "BaselineQuery",
    "BaselineSource",
    "RecomputeQuery",
    "RecomputeResult",
    "RecomputeThreshold",
    "SourceChangedEvent",
    "WatchCandidate",
    "watch_candidates",
]
