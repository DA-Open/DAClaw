"""Bounded, exact reconciliation of two months of approved CSVs."""

from collections import Counter
import csv
from datetime import date
from decimal import Decimal
from hashlib import sha256
import io
from pathlib import Path
import re
from typing import Annotated, Literal
import unicodedata

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, model_validator


RECIPE = "order_refunds.v1"
ANALYSIS_CAPABILITY = "order_refund_analysis@1"
GOAL = "核对已确认项目月份的订单与退款。"
OUTPUT_MODEL = "order_refund_totals"
MAX_INPUT_BYTES = 4 * 1024 * 1024
MAX_ROWS = 20_000
_MONEY = re.compile(r"(?:0|[1-9][0-9]{0,13})(?:\.[0-9]{1,2})?")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_POLICY = {"净额": "订单金额-退款金额", "订单归属": "下单日期", "退款归属": "退款入账日期"}
Month = Annotated[str, Field(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")]
Column = Annotated[str, Field(min_length=1, max_length=96)]


def _explicit_confirmation(value):
    if not value:
        raise ValueError("请明确确认本次操作")
    return value


Confirmation = Annotated[StrictBool, AfterValidator(_explicit_confirmation)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Source(_Input):
    role: Literal["orders", "refunds"]
    month: Month
    source_id: str = Field(pattern=r"^source_[a-f0-9]{32}$")
    revision: int = Field(strict=True, gt=0, le=2**63 - 1)


class Columns(_Input):
    key: Column
    date: Column
    amount: Column

    @model_validator(mode="after")
    def distinct_columns(self):
        if len({self.key, self.date, self.amount}) != 3:
            raise ValueError("键、日期和金额必须对应不同的列")
        return self


class FieldMap(_Input):
    orders: Columns
    refunds: Columns


class OrderRefundRequest(_Input):
    months: list[Month] = Field(min_length=2, max_length=2)
    inputs: list[Source] = Field(min_length=4, max_length=4)
    columns: FieldMap
    policy_snapshot_id: str = Field(pattern=r"^snapshot_[a-f0-9]{32}$")
    method_id: str | None = Field(default=None, pattern=r"^pmethod_[a-f0-9]{32}$")
    output: Literal["summary", "table"] = "summary"
    confirm: Confirmation

    @model_validator(mode="after")
    def roles_by_month(self):
        positions = {(row.role, row.month) for row in self.inputs}
        expected = {(role, month) for role in ("orders", "refunds") for month in self.months}
        if len(expected) != 4 or positions != expected or len({row.source_id for row in self.inputs}) != 4:
            raise ValueError("两个不同月份均需一张订单表和一张退款表，不可重复选表")
        return self

    def version_selection(self):
        return {item.source_id: item.revision for item in sorted(self.inputs, key=lambda row: (row.month, row.role))}


def aliases(plan, pins):
    paths = {pin["id"]: pin["logical"] for pin in pins}
    months = sorted(plan.months)
    return {f"{source.role}_{months.index(source.month) + 1}": paths[source.source_id]
            for source in sorted(plan.inputs, key=lambda row: (row.month, row.role))}


def policy_evidence(sources):
    """Extract explicit definitions and retain their original byte ranges."""
    seen = {}
    references = []
    for meta, raw in sources:
        ranges = []
        offset = 0
        for line in raw.splitlines(keepends=True):
            end = offset + len(line)
            text = unicodedata.normalize("NFKC", line.decode("utf-8-sig"))
            match = re.fullmatch(r"(净额|订单归属|退款归属)\s*[:=]\s*(\S.*)", text.strip().lstrip("#*- ").strip())
            if match:
                key, value = match.groups()
                definition = re.sub(r"\s+", "", value).rstrip("。")
                if definition != _POLICY[key]:
                    raise ValueError("口径存在冲突或超出支持范围，请重新核对文件。")
                seen[key] = definition
                ranges.append([offset, end])
            offset = end
        if not ranges:
            raise ValueError("所选口径文件未找到可核对的显式定义。")
        references.append({k: meta[k] for k in ("relative_path", "file_sha256")} | {"byte_ranges": ranges})
    if seen != _POLICY:
        raise ValueError("缺少净额、订单归属或退款归属的明确口径。")
    return {"rule": "refund_posting_month", "sources": references}


def _records(path, expected_digest, columns, month, role):
    with path.open("rb") as file:
        data = file.read(MAX_INPUT_BYTES + 1)
    if not data or len(data) > MAX_INPUT_BYTES or sha256(data).hexdigest() != expected_digest:
        raise ValueError(f"{month} {role} 输入文件与已确认版本不符或超限。")
    try:
        text = data.decode("utf-8-sig")
        if "\0" in text:
            raise ValueError("输入不是 UTF-8 CSV。")
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        fields = [column.strip() for column in next(reader, ())]
        requested = (columns.key, columns.date, columns.amount)
        if not fields or len(set(fields)) != len(fields) or not set(requested).issubset(fields):
            raise ValueError("缺少已确认字段，或存在重复表头。")
        positions = [fields.index(column) for column in requested]
        for number, row in enumerate(reader, 1):
            if number > MAX_ROWS or len(row) != len(fields):
                raise ValueError("数据行达到上限或列数不一致。")
            order, when, value = (row[i] for i in positions)
            if not order or len(order) > 160 or order != order.strip() or not order.isprintable():
                raise ValueError("订单键为空或格式不稳定。")
            if not _DATE.fullmatch(when):
                raise ValueError("日期格式无效。")
            try:
                row_month = date.fromisoformat(when).isoformat()[:7]
            except ValueError:
                raise ValueError("日期格式无效。") from None
            if row_month != month:
                raise ValueError("记录日期不属于所确认的月份。")
            if not _MONEY.fullmatch(value):
                raise ValueError("金额须是非负、最多两位小数的十进制数字。")
            yield order, Decimal(value)
    except (UnicodeDecodeError, csv.Error):
        raise ValueError(f"{month} {role}: CSV 编码或引用格式无效。") from None
    except ValueError as exc:
        raise ValueError(f"{month} {role}: {exc}") from None


def summarize(plan, sources):
    """Compute totals using exact decimals, preserving all order keys as text."""
    months = sorted(plan["months"])
    columns = FieldMap.model_validate(plan["columns"])
    order_keys = set()
    refunds_per_order = {month: Counter() for month in months}
    values = {month: [0, Decimal(0), 0, Decimal(0)] for month in months}
    for role in ("orders", "refunds"):
        for offset, month in enumerate(months, 1):
            source = sources[f"{role}_{offset}"]
            path = Path(source["path"])
            if path.suffix.lower() != ".csv":
                raise ValueError("订单与退款核算只接受已注册 CSV。")
            bucket = values[month]
            for order, amount in _records(path, source["sha256"], getattr(columns, role), month, role):
                if role == "orders":
                    if order in order_keys:
                        raise ValueError("订单键重复，无法保证关联基数。")
                    order_keys.add(order)
                    bucket[0] += 1
                    bucket[1] += amount
                else:
                    if order not in order_keys:
                        raise ValueError("有退款找不到已选订单来源。")
                    refunds_per_order[month][order] += 1
                    bucket[2] += 1
                    bucket[3] += amount
            if role == "orders" and not bucket[0]:
                raise ValueError(f"{month} 订单源没有可核对的数据。")
    results = []
    for month, (order_rows, gross, refund_rows, refunds) in values.items():
        counts = refunds_per_order[month]
        results.append({
            "month": month, "order_rows": order_rows, "refund_rows": refund_rows,
            "gross_amount": gross, "refund_amount": refunds, "net_amount": gross - refunds,
            "matched_orders": len(counts), "max_refunds": max(counts.values(), default=0),
        })
    return results
