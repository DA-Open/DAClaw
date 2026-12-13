"""The text and result contracts for the bounded column frequency recipe."""

from collections import Counter
import json
import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator


RECIPE = "column_counts@1"
OUTPUT_MODEL = "column_counts"
MAX_INPUT_BYTES = 1024 * 1024
MAX_RESULT_BYTES = 64 * 1024
MAX_ROWS = 10_000
MAX_GROUPS = 100
MAX_COLUMNS = 128
MAX_HEADER_BYTES = 128
MAX_CELL_BYTES = 1024

# The bound also limits how far a malformed quoted field can be scanned.
_FIELD = re.compile(rf'"(?:[^"]|""){{0,{MAX_CELL_BYTES}}}"|[^",\r\n]{{0,{MAX_CELL_BYTES}}}')
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _column_name(value: str) -> str:
    if not value.strip() or len(value.encode("utf-8")) > MAX_HEADER_BYTES:
        raise ValueError("CSV header names must be nonblank and at most 128 UTF-8 bytes")
    if _CONTROL.search(value) or any(character in value for character in "\r\n\t"):
        raise ValueError("CSV header names must not contain control characters")
    return value


ColumnName = Annotated[str, AfterValidator(_column_name)]


def _validate_cell(value: str):
    if len(value.encode("utf-8")) > MAX_CELL_BYTES or _CONTROL.search(value):
        raise ValueError("CSV cells must be at most 1024 UTF-8 bytes and contain no control characters except whitespace")


def _sort_key(value: str | None):
    return value is not None, value or ""


class FrequencyGroup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    value: str | None
    count: int = Field(ge=1, le=MAX_ROWS)

    @field_validator("value")
    @classmethod
    def check_value(cls, value):
        if value is not None:
            if not value:
                raise ValueError("use null for an empty CSV field")
            _validate_cell(value)
        return value


class FrequencyResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    total_rows: int = Field(ge=1, le=MAX_ROWS)
    groups: list[FrequencyGroup] = Field(min_length=1, max_length=MAX_GROUPS)

    @model_validator(mode="after")
    def check_groups(self):
        values = [group.value for group in self.groups]
        if not any(value is not None for value in values):
            raise ValueError("the selected CSV column contains only empty fields")
        if values != sorted(set(values), key=_sort_key):
            raise ValueError("frequency groups must be unique and ordered with null first, then text")
        if self.total_rows != sum(group.count for group in self.groups):
            raise ValueError("group counts must sum to the reported record count")
        encoded = json.dumps(self.model_dump(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        if len(encoded) > MAX_RESULT_BYTES:
            raise ValueError("the canonical frequency result exceeds 64 KiB")
        return self


class FixedJobPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    recipe: Literal["column_counts@1"]
    column: ColumnName
    result: FrequencyResult
    pipeline_version: str = Field(pattern=r"^[0-9a-f]{64}$")


def _records(text):
    position = 0
    while position < len(text):
        row = []
        while True:
            match = _FIELD.match(text, position)
            raw = match[0]
            value = raw[1:-1].replace('""', '"') if raw.startswith('"') else raw
            _validate_cell(value)
            row.append(value)
            if len(row) > MAX_COLUMNS:
                raise ValueError("the CSV exceeds 128 columns")
            position = match.end()
            if position == len(text):
                yield row
                return
            delimiter = text[position]
            if delimiter == ",":
                position += 1
            elif delimiter == "\n" or text.startswith("\r\n", position):
                position += 1 if delimiter == "\n" else 2
                break
            else:
                raise ValueError("invalid CSV quoting, cell length or record separator")
        yield row


def csv_column(data: bytes, column: str) -> list[str | None]:
    """Read exactly one named column, without altering its text or line endings."""
    if not 0 < len(data) <= MAX_INPUT_BYTES:
        raise ValueError("select a nonempty CSV of at most 1 MiB")
    _column_name(column)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("the selected CSV must use UTF-8") from None
    records = _records(text)
    headers = next(records, [])
    if not headers:
        raise ValueError("the CSV needs an explicit header row")
    for header in headers:
        _column_name(header)
    if len(set(headers)) != len(headers):
        raise ValueError("CSV header names must be unique")
    if column not in headers:
        raise ValueError("the selected column does not exist in the CSV header")
    index = headers.index(column)
    values = []
    for record in records:
        if len(record) != len(headers):
            raise ValueError("CSV records must have the same width as the header")
        if len(values) == MAX_ROWS:
            raise ValueError("the selected CSV exceeds 10000 records")
        values.append(record[index] or None)
    if not values:
        raise ValueError("the selected CSV has no data records")
    if all(value is None for value in values):
        raise ValueError("the selected CSV column contains only empty fields")
    return values


def frequency_result(counts: list[tuple[str | None, int]], total_rows: int) -> FrequencyResult:
    if len(counts) > MAX_GROUPS:
        raise ValueError("the selected column exceeds 100 distinct values")
    groups = [{"value": value, "count": count} for value, count in sorted(counts, key=lambda pair: _sort_key(pair[0]))]
    return FrequencyResult.model_validate({"total_rows": total_rows, "groups": groups})


def count_csv(data: bytes, column: str) -> dict:
    values = csv_column(data, column)
    return frequency_result(list(Counter(values).items()), len(values)).model_dump()
