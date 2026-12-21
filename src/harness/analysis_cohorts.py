"""Small, deterministic checks on the returned projection. No access to source files."""
from __future__ import annotations

import csv
import io
import re
from datetime import datetime


def predictive_question(intent: str) -> bool:
    return bool(re.search(
        r"\b(?:early[- ]warning|leading indicators?|predict(?:s|ive|ing|ions?)?|forecast(?:s|ing)?|advance signals?)\b"
        r"|预警|预测|先行指标|提前识别", intent, re.I))


def identifier_list(column: str, value: str) -> frozenset[str]:
    """Accept only complete, homogeneous lists in explicit identifier fields."""
    if (not re.search(r"(?:^|_)(?:ids|codes|identifiers)$", column, re.I)
            or not value or len(value) > 4096):
        return frozenset()
    ids = [item.strip() for item in value.split(",")]
    if len(ids) > 128 or not all(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{1,63}", item) for item in ids):
        return frozenset()
    return frozenset(ids)


def cohort_limits(result: dict) -> set[str]:
    """Notice positive overlap in a bounded, complete result. Absence is never proof of separation."""
    if (result.get("capped") or result.get("science") or not 2 <= result["row_count"] <= 10_000
            or len(result["csv"]) > 1_000_000):
        return set()
    columns = result["columns"]
    names = [name.casefold() for name in columns]
    if len(names) != len(set(names)):
        return set()
    groups = [i for i, name in enumerate(names) if name in {
        "group", "grp", "cohort", "population", "arm", "segment", "comparison_group", "分组", "组别"}]
    singles = [i for i, name in enumerate(names) if re.search(r"(?:^|_)(id|identifier)$", name)]
    lists = [i for i, name in enumerate(names) if re.search(r"(?:^|_)(ids|codes|identifiers)$", name)]
    dates = [i for i, name in enumerate(names) if name in {
        "date", "observation_date", "as_of_date", "cutoff_date", "snapshot_date", "event_date", "日期"}]
    totals = not lists and not singles and any(name in {
        "n", "sample_size", "count", "subjects", "observations", "members", "样本数", "样本量"} for name in names)
    if len(groups) != 1 or not (lists or len(singles) == 1 or totals):
        return set()

    members = {}
    observations = {}
    issues = set()
    first_group = None
    rows = csv.reader(io.StringIO(result["csv"], newline=""), strict=True)
    try:
        if next(rows, None) != columns:
            return set()
        count = 0
        for row in rows:
            count += 1
            if len(row) != len(columns):
                return set()
            group = row[groups[0]]
            if not group.strip():
                continue
            if totals:
                # Marginal totals cannot answer a question about joint membership.
                if first_group is None:
                    first_group = group
                elif group != first_group:
                    issues.add("aggregate_groups")
                continue
            # Distinct list columns may index different populations. Never mix their keys.
            for i in lists:
                for key in identifier_list(names[i], row[i]):
                    if members.setdefault((i, key), group) != group:
                        issues.add("shared_members")
            if len(singles) != 1 or not (key := row[singles[0]]).strip():
                continue
            if members.setdefault((singles[0], key), group) != group:
                issues.add("shared_members")
            if len(dates) == 1:
                try:
                    # SQL often emits the date as a midnight timestamp.
                    # Preserve any time component to avoid merging separate snapshots.
                    stamp = datetime.fromisoformat(row[dates[0]])
                except ValueError:
                    continue
                if observations.setdefault((key, stamp), group) != group:
                    issues.add("shared_observations")
    except csv.Error:
        return set()
    if count != result["row_count"]:
        return set()
    if "shared_observations" in issues:
        issues.discard("shared_members")
    return issues
