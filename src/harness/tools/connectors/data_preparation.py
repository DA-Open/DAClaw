"""Bounded, read-only source checks in the SQL process, before the first DA query."""

import json
import re

import duckdb

# Same treatment of placeholders as the materialized DE quality checks. Here
# they are signals only. 'Other' or 'NA' can be a legitimate business value.
PLACEHOLDERS = ("unknown", "other", "others", "n/a", "na", "none", "null", "", "未知", "其他")
_ROWS = 32768
_TABLES = 4
_COLUMNS = 16
_NUMERIC = re.compile(r"(?:U?(?:TINY|SMALL|BIG|HUGE)?INT(?:EGER)?|FLOAT|DOUBLE|DECIMAL\(\d+,\d+\))$")
_UNIT = re.compile(r"(?:^|_)(?:unit|uom|unit_of_measure|currency|currency_code)$|(?:单位|币种)$", re.I)
_KEY = re.compile(r"(?:^|_)(?:id|key|code)$|(?:Id|ID|Key|Code|编号|编码|单号)$")
_DATE_NAME = re.compile(r"date|time|(?:^|_)(?:day|dt|at)$|日期|时间", re.I)
_TEXT_ROWS = 256
_DATE_COLUMNS = 4
_NUMBER_COLUMNS = 4


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _literal(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def register_label_key(con):
    # Only a comparison aid. Keep the identical expression in DE, DA and
    # evidence replay, without asking callers to embed regexes in their SQL.
    con.execute(r"""
        CREATE OR REPLACE TEMP MACRO dara_label_key(label_value) AS
            nullif(regexp_replace(lower(nfc_normalize(cast(label_value as varchar))),
                                  '[\p{P}\p{Z}\p{Cf}\s]+', '', 'g'), '')
    """)


def register_date_parser(con):
    # DuckDB %Y also accepts '2-3-04'. Require a four-digit year and omit
    # numeric day/month orders that need a source convention.
    formats = [date + clock for date in ("%Y-%m-%d", "%Y/%m/%d", "%Y年%m月%d日")
               for clock in ("", " %H:%M", " %H:%M:%S")]
    formats.extend(("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S.%f"))
    formats.extend(date + clock for date in ("%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y")
                   for clock in ("", " %H:%M", ", %H:%M", " at %I:%M %p"))
    con.execute(f"""
        CREATE OR REPLACE TEMP MACRO dara_try_timestamp(v) AS
        CASE WHEN length(v)<=128 AND regexp_matches(trim(v), '^(?:[0-9]{{1,2}} +[A-Za-z]+ +|[A-Za-z]+ +[0-9]{{1,2}}, *)?[1-9][0-9]{{3}}([^0-9]|$)')
             THEN try_strptime(trim(v), [{", ".join(map(_literal, formats))}]) END
    """)


def _text_hints(con, view, selected):
    """Share the date sample. A numeric-looking shape never authorizes a conversion."""
    names = [name for name, kind in selected if kind == "VARCHAR" and len(name) < 96 and name.isprintable()]
    names.sort(key=lambda name: not _DATE_NAME.search(name))
    dates = names[:_DATE_COLUMNS]
    numeric = [name for name in names if not (_KEY.search(name) or _UNIT.search(name) or _DATE_NAME.search(name))]
    # Keep the original prefix and sample the other end of the bounded projection.
    if len(numeric) > 2 * _NUMBER_COLUMNS:
        numeric = numeric[:_NUMBER_COLUMNS] + numeric[-_NUMBER_COLUMNS:]
    names = list(dict.fromkeys(dates + numeric))
    if not names:
        return {}
    fields = ", ".join(f"left({_quoted(name)}, 129)" for name in names)
    unsigned = r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?"
    amount = rf"[+-]?{unsigned}"
    rows = con.execute(rf"""
        WITH cells AS (SELECT unnest([{", ".join(map(_literal, names))}]) AS field,
                              unnest([{fields}]) AS raw FROM (SELECT * FROM {_quoted(view)} LIMIT {_TEXT_ROWS})),
        parsed AS (SELECT field, nullif(trim(raw), '') AS txt, dara_try_timestamp(raw) AS ts,
                          length(raw)<=128 AND isfinite(try_cast(raw AS DOUBLE)) AS finite FROM cells)
        SELECT field, count(*), count(*)-count(txt), count(txt)-count(ts),
               count_if(ts IS NOT NULL AND regexp_matches(txt, '^[0-9]{{4}}-')),
               count_if(ts IS NOT NULL AND regexp_matches(txt, '^[0-9]{{4}}/')),
               count_if(ts IS NOT NULL AND regexp_matches(txt, '^[0-9]{{4}}年')),
               count_if(ts IS NOT NULL AND regexp_matches(txt, '^[0-9]{{1,2}} ')),
               count_if(ts IS NOT NULL AND regexp_matches(txt, '^[a-zA-Z]')),
               count_if(ts IS NULL AND regexp_matches(txt, '^[0-9]{{1,2}}[-/][0-9]{{1,2}}[-/][0-9]')),
               count(*) FILTER (WHERE finite),
               count_if(regexp_full_match(txt, '[+-]?[0-9]{{1,3}}(,[0-9]{{3}})+(\.[0-9]+)?')),
               count_if(regexp_full_match(txt, '[+-]?[0-9]+(\.[0-9]+)?\s*%')),
               count_if(regexp_full_match(txt, '[+-]?[0-9]+(\.[0-9]+)?\s*[\p{{L}}]+')),
               count_if(regexp_full_match(txt, '(?:\p{{Sc}}\s*{amount}|{amount}\s*\p{{Sc}})')),
               count_if(regexp_full_match(txt, '\(\s*\p{{Sc}}?\s*{unsigned}\s*\)')),
               count(*) FILTER (WHERE regexp_matches(txt, '[^0-9[:punct:]\s]["'']?\s*[,;，；、|]\s*["'']?[^0-9[:punct:]\s]')),
               count(*) FILTER (WHERE regexp_matches(txt, '\S+[ ]+\S+[ ]+\S+|[一-鿿]{{8,}}')
                                      AND regexp_matches(txt, '[^0-9[:punct:]\s]'))
        FROM parsed GROUP BY field
    """).fetchall()
    hints = {}
    for (name, total, missing, unresolved, *counts, uncertain, finite, grouped, percent,
         suffix, symbol, parens, lists, phrases) in rows:
        formats = {k: n for k, n in zip(("Y-M-D", "Y/M/D", "年月日", "D Mon Y", "Mon D Y"), counts) if n}
        if name in dates and ((formats and (len(formats) > 1 or unresolved or _DATE_NAME.search(name)))
                              or (uncertain and _DATE_NAME.search(name))):
            hints[name] = {"date_prefix": {"rows": total, "missing": missing, "unresolved": unresolved, "formats": formats}}
        elif name in numeric and finite < total - missing:
            # Repeated letters alone could be model codes, not units.
            shapes = sum(bool(n) for n in (finite, grouped, percent, suffix, symbol, parens))
            if shapes >= 2 or max(finite, grouped, percent, symbol, parens) >= 2:
                hints[name] = {"numeric_prefix": {"rows": total, "missing": missing, "finite": finite,
                                                  "unresolved": total - missing - finite, "comma_groups": grouped,
                                                  "percent": percent, "letter_suffix": suffix, "currency_symbol": symbol,
                                                  "parenthesized": parens}}
        # Prefix shape only. Do not infer a delimiter or export sample values.
        if name in numeric:
            # Require stronger support for prose than for a separator between words.
            for key, hits, share in (("list_candidates", lists, 1), ("phrase_candidates", phrases, 2)):
                if hits >= 2 and hits * 3 >= share * (total - missing):
                    hints.setdefault(name, {}).update({key: hits, "text_rows": total})
                    break
    return hints


def _profile(con, view, width):
    schema = con.execute(f"DESCRIBE {_quoted(view)}").fetchall()
    columns = [(name, kind) for name, kind, *_ in schema
               if not kind.endswith("]") and not kind.startswith(("STRUCT(", "MAP(", "UNION(", "BLOB", "JSON"))]
    if not columns:
        return {"view": view, "unavailable": True, "reason": "no_scalar_columns"}
    counts = ["count(*)"]
    # Keep late join keys and text dimensions in view even on wide exports.
    if len(columns) > width:
        columns.sort(key=lambda pair: (not _KEY.search(pair[0]), pair[1] != "VARCHAR", not _DATE_NAME.search(pair[0])))
    selected = columns[:width]
    for name, kind in selected:
        col = _quoted(name)
        counts.append(f"count({col})")
        if kind != "VARCHAR":
            counts.append(f"count(distinct {col})")
            if _NUMERIC.fullmatch(kind) and not _KEY.search(name):
                magnitude = f"abs(cast({col} as double))"
                # One bounded aggregate on the same rows. Exclude zero so a
                # change in zero share alone cannot suggest a scale change.
                counts.extend((f"count(*) filter(where {col}=0)",
                               f"count(*) filter(where isfinite({magnitude}) and {col}<>0)",
                               f"count(*) filter(where isfinite({magnitude}) and {col}<0)",
                               f"quantile_disc({magnitude}, 0.5) filter(where isfinite({magnitude}) and {col}<>0)"))
            continue
        # Compare distinct counts on the *same* subset. Never group the
        # underlying data on this lossy key, or treat a collision as a match.
        short = f"case when length({col}) <= 128 then {col} end"
        values = ", ".join(map(_literal, PLACEHOLDERS))
        key = f"dara_label_key({short})"
        counts.extend((
            f"count({short})", f"count(distinct {short})",
            f"count_if(lower(trim({short})) in ({values}))",
            f"count(distinct lower(trim({short}))) filter(where {key} is not null)",
            f"count(distinct {key})",
            f"count_if(regexp_matches(trim({short}), '^0[0-9]+$'))",
        ))
        if _UNIT.search(name):
            tag = f"nullif(trim({short}), '')"
            counts.extend((f"count(distinct {tag})", f"sha256(min({tag}))"))
    # A sentinel row distinguishes exact coverage from a prefix, including
    # tables that have exactly the limit. All inspected rows count in the stats.
    projection = ", ".join(_quoted(name) for name, _ in selected)
    sql = f"SELECT {', '.join(counts)} FROM (SELECT {projection} FROM {_quoted(view)} LIMIT {_ROWS + 1})"
    values = iter(con.execute(sql).fetchone())
    rows = next(values)
    hints = _text_hints(con, view, selected)
    stats = []
    for name, kind in selected:
        present = next(values)
        stat = {"column": name[:96], "type": kind[:64], "nulls": rows - present}
        if kind == "VARCHAR":
            short, distinct, placeholders, trimmed, folded, padded = (next(values) for _ in range(6))
            if not padded or "date_prefix" in hints.get(name, {}):
                stat.update(hints.get(name, {}))
            stat.update(long_values=present - short, placeholders=placeholders or 0,
                        label_collisions=trimmed - folded, leading_zeros=padded or 0)
            if _UNIT.search(name):
                units, fingerprint = next(values), next(values)
                stat["unit_labels"] = units
                if units == 1 and not stat["long_values"] and not stat["placeholders"]:
                    stat["unit_digest"] = fingerprint
        else:
            distinct = next(values)
            if _NUMERIC.fullmatch(kind) and not _KEY.search(name):
                zeros, nonzero, negative, typical = (next(values) for _ in range(4))
                stat["zeros"] = zeros
                if present > zeros + nonzero:
                    stat["nonfinite"] = present - zeros - nonzero
                if nonzero >= 8:
                    stat["abs_nonzero_p50"] = typical
                    if negative in (0, nonzero):
                        stat["nonzero_sign"] = -1 if negative else 1
        stats.append(stat | {"distinct": distinct})
    return {"view": view, "rows_checked": rows, "sampled": rows > _ROWS,
            "columns_skipped": len(schema) - len(stats), "columns": stats}


def prepare_sources(con, tables):
    register_label_key(con)
    register_date_parser(con)
    views = list(tables.values())[:_TABLES]
    profiles = []
    for view in views:
        try:
            profiles.append(_profile(con, view, _COLUMNS // len(views)))
        except duckdb.OutOfMemoryException:
            profiles.append({"view": view, "unavailable": True, "reason": "memory_limit"})
            break
        except (duckdb.NotImplementedException, duckdb.ConversionException, duckdb.InvalidInputException):
            # A type unsupported by these advisory aggregates must not hide a
            # previously readable table. Make the missing check explicit.
            profiles.append({"view": view, "unavailable": True, "reason": "unsupported_values"})
    return {"tables": profiles, "tables_skipped": len(tables) - len(profiles)}


def join_candidates(previous, review):
    """Use existing counts, never infer a foreign key from matching names."""
    seen = {}
    candidates = []
    for source in [*(item.get("de_review", {}) for item in previous), review]:
        for table in source.get("tables", ()):
            for stat in table.get("columns", ()):
                if len(stat["column"]) >= 96 or stat.get("long_values"):
                    continue
                name = stat["column"].casefold()
                if not table["rows_checked"] - stat["nulls"]:
                    continue
                repeats = stat["distinct"] < table["rows_checked"] - stat["nulls"]
                if source is review:
                    for other, kind, repeated, sampled in seen.get(name, ()):
                        useful = _KEY.search(stat["column"]) or repeats or repeated or kind != stat["type"]
                        if other == table["view"] or not useful:
                            continue
                        candidates.append({"column": stat["column"], "left": other, "right": table["view"],
                                           "types": [kind, stat["type"]], "repeats": [repeated, repeats],
                                           "sampled": sampled or table["sampled"]})
                seen.setdefault(name, []).append((table["view"], stat["type"], repeats, table["sampled"]))
    candidates.sort(key=lambda pair: (not _KEY.search(pair["column"]), not all(pair["repeats"]),
                                      pair["types"][0] == pair["types"][1]))
    return candidates[:4]


def _differences(a, b, left, right):
    reasons = []
    if a.get("unit_digest") and b.get("unit_digest") and a["unit_digest"] != b["unit_digest"]:
        reasons.append("different_unit_labels")
    if min(left, right) >= 8 and ("zeros" in a or "zeros" in b):
        # A completely missing column can be inferred as VARCHAR.
        for key in ("nulls", "zeros"):
            if key in a and key in b and 2 * abs(a[key] * right - b[key] * left) >= left * right:
                reasons.append(key + "_share_shift")
        x, y = a.get("abs_nonzero_p50"), b.get("abs_nonzero_p50")
        if x and y and max(x, y) >= 10 * min(x, y):
            reasons.append("nonzero_scale_shift")
        if a.get("nonzero_sign", 0) * b.get("nonzero_sign", 0) < 0:
            reasons.append("opposite_nonzero_signs")
    return reasons


def comparison_hints(previous, review):
    """Compare only matching observed layouts in this authorized task."""
    seen, hints = [], []
    for source in [*(item.get("de_review", {}) for item in previous), review]:
        for table in source.get("tables", ()):
            fields = {c["column"]: c for c in table.get("columns", ())}
            if len(fields) < 2 or table.get("columns_skipped") or any(len(name) >= 96 for name in fields):
                continue
            if source is review:
                for other, prior in seen:
                    if fields.keys() != prior.keys() or table["view"] == other["view"]:
                        continue
                    left, right = other["rows_checked"], table["rows_checked"]
                    for name, b in fields.items():
                        if reasons := _differences(prior[name], b, left, right):
                            hints.append({"left": other["view"], "right": table["view"], "column": name,
                                          "sampled": other["sampled"] or table["sampled"], "signals": reasons})
            seen.append((table, fields))
    hints.sort(key=lambda item: "different_unit_labels" not in item["signals"])
    return hints[:4]


def mark_driver_candidates(review):
    """Classify measured shapes. Do not rescan, infer an outcome or select a test."""
    from ...dialogue_presentation import secret_field

    for table in review["tables"]:
        for item in table.get("columns", ()):
            name = item["column"]
            n = table["rows_checked"] - item["nulls"]
            levels = item["distinct"]
            if (n < 5 or _KEY.search(name) or _UNIT.search(name) or secret_field(name)
                    or item.get("date_prefix") or item.get("leading_zeros") or len(name) >= 96):
                continue
            if item.get("numeric_prefix"):
                role = "verify units"
            elif 2 <= levels <= min(10, n // 2) and not item.get("long_values"):
                role = "group contrasts"
            elif _NUMERIC.fullmatch(item["type"]) and levels >= 3:
                role = "numeric relationships"
            elif item.get("list_candidates") or item.get("phrase_candidates"):
                role = "recurring terms"
            else:
                continue
            item["candidate"] = role


def preparation_summary(review):
    lines = ["DE check (distinct non-null counts; long text >128 chars excluded):"]
    collisions = False
    repeated_keys = False
    dates = []
    text_hint = False
    for table in review["tables"]:
        if table.get("unavailable"):
            lines.append(f"{table['view']}: checks unavailable, inspect with SQL.")
            continue
        coverage = "prefix sample" if table["sampled"] else "all"
        fields = []
        for item in table["columns"]:
            label = json.dumps(item["column"], ensure_ascii=False)
            notes = [f"{item[k]} {k}" for k in ("nulls", "nonfinite", "long_values", "placeholders", "label_collisions", "leading_zeros")
                     if item.get(k)]
            if item.get("candidate"):
                notes.append("possible " + item["candidate"])
            if _KEY.search(item["column"]) and not _UNIT.search(item["column"]) and not item.get("long_values"):
                repeats = table["rows_checked"] - item["nulls"] - item["distinct"]
                if repeats > 0:
                    repeated_keys = True
                    notes.append(f"candidate key repeats in {repeats} additional rows")
            for key, shape in (("list_candidates", "list"), ("phrase_candidates", "phrase")):
                if item.get(key):
                    notes.append(f"possible {shape} in {item[key]}/{item['text_rows']} prefix rows")
                    text_hint = True
            if item.get("unit_labels", 0) > 1:
                notes.append(f"{item['unit_labels']} unit labels; check before combining")
            if item.get("zeros") and item["nulls"]:
                notes.append(f"{item['zeros']} zeros")
            if hint := item.get("numeric_prefix"):
                markers = ", ".join(f"{k}={hint[k]}" for k in
                                    ("comma_groups", "percent", "letter_suffix", "currency_symbol", "parenthesized")
                                    if hint.get(k))
                notes.append(f"prefix finite DOUBLE={hint['finite']}/{hint['rows']}, missing={hint['missing']}, "
                             f"unresolved={hint['unresolved']}" + (f", {markers}" if markers else "")
                             + f"; verify isfinite(TRY_CAST({_quoted(item['column'])} AS DOUBLE)) and units")
                if hint.get("parenthesized"):
                    notes.append("verify sign convention before computing totals")
            if (hint := item.get("date_prefix")) and len(dates) < 4:
                parsed = hint["rows"] - hint["missing"] - hint["unresolved"]
                formats = ", ".join(f"{k}={v}" for k, v in hint["formats"].items()) or "check date order"
                dates.append(f'{table["view"]} date prefix: dara_try_timestamp({_quoted(item["column"])}) '
                             f'parsed={parsed}/{hint["rows"]} ({formats}), missing={hint["missing"]}, '
                             f'unresolved={hint["unresolved"]}')
            collisions |= bool(item.get("label_collisions"))
            count = "unchecked" if item.get("long_values") and not item["distinct"] else item["distinct"]
            fields.append(f"{label}={count}" + (" (" + ", ".join(notes) + ")" if notes else ""))
        if table["columns_skipped"]:
            fields.append(f"{table['columns_skipped']} columns unchecked")
        lines.append(f"{table['view']} ({coverage} {table['rows_checked']} rows): " + ", ".join(fields))
    if repeated_keys:
        lines.append("Check grain before totals. Compare keys at each level, such as header and detail. "
                     "Repeated keys can represent separate contributions. Verify the business unit against "
                     "source records before collapsing rows.")
    if text_hint:
        lines.append("If relevant, verify text structure. Compare recurring terms or list items with the "
                     "outcome, counting each source entity once per term. Check support and baseline.")
    if dates:
        lines.extend(dates)
        lines.append("In data.query count non-NULL parses vs count(*) before filtering. "
                     "Missing, unsupported or ambiguous dates return NULL. Check unresolved rows.")
    if review["tables_skipped"]:
        lines.append(f"{review['tables_skipped']} tables unchecked.")
    if hints := review.get("comparison_hints"):
        lines.append("Source comparison hints (matching columns; >=10x nonzero absolute P50 or "
                     ">=50 percentage point shift for shares). Verify units and populations before combining. "
                     "Do not convert from a hint. " + json.dumps(hints, ensure_ascii=False, separators=(",", ":")))
    if links := review.get("join_candidates"):
        lines.append("Name matches (* repeats, ~ sample). Check type, grain and unmatched rows.")
        for link in links:
            left, right = (f"{link[side]}({kind}{'*' if repeated else ''})"
                           for side, kind, repeated in zip(("left", "right"), link["types"], link["repeats"]))
            lines.append(f"{link['column']!r}: {left} ↔ {right}" + (" ~" if link["sampled"] else ""))
        if any(any(link["repeats"]) for link in links):
            lines.append("Existence: use EXISTS. Totals: check composite keys or preaggregate.")
    if collisions:
        lines.append("label_collisions remain AFTER lower(trim()). For entity totals compare raw groups "
                     "against dara_label_key(label) in SQL. "
                     "This candidate key ignores case, punctuation and spaces, keeps non-Latin letters "
                     "and returns NULL for empty keys. Verify leading variants using independent attributes. "
                     "Compare grouping on the requested entity with and without optional attributes. "
                     "Missing attributes are not evidence of different entities. Reconcile formats and units. "
                     "Keep ambiguous entities and individual transactions separate.")
    return "\n".join(lines)
