"""Gaia2 official daemon/replay bridge. Runs only inside the native sandbox."""

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time

if __package__:
    from .gaia2_native_data import MAX_DIAGNOSTIC_CALLS, read_scenario
else:
    from gaia2_native_data import MAX_DIAGNOSTIC_CALLS, read_scenario

_CLOCK = Path("/tmp/faketime.rc")
_BACKING = Path("/assets")
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_EVENT_LABEL = re.compile(r"[A-Za-z0-9_.-]{1,120}")
_PAUSE = 0.5
_OBSERVATION_LIMIT = 3200
_EMPTY_COLLECTION_FIELDS = {"rent-a-flat.search-apartments": {"record_id", "apartment_id", "price", "bedrooms", "name", "saved"}}
_SAVED_APARTMENTS = "rent-a-flat.list-saved-apartments"


class _Unavailable(ValueError):
    pass


def _observe_soft_fallback(checkers, counts=None):
    original = checkers.soft_compare
    fallbacks = []

    def observe(*args, **kwargs):
        result = original(*args, **kwargs)
        if result[1] == "no LLM, hard-only":
            fallbacks.append(True)
        elif counts is not None:
            counts[{True: "matched", False: "rejected", None: "inconclusive"}[result[0]]] += 1
        return result

    checkers.soft_compare = observe
    return fallbacks


def _paths(node):
    if isinstance(node, list):
        for child in node:
            yield from _paths(child)
    elif isinstance(node, dict):
        if isinstance(node.get("real_path"), str):
            yield node["real_path"]
        for child in node.values():
            if isinstance(child, (list, dict)):
                yield from _paths(child)


def _check_backing(data, names, app_to_cli, mode):
    backing = _BACKING.resolve()
    file_apps = [app for app in data.get("apps", ())
                 if app_to_cli.get(app.get("class_name")) == "cloud-drive"
                 or app_to_cli.get(app.get("name")) == "cloud-drive"]
    paths = {path for app in file_apps for path in _paths(app.get("app_state"))}
    uses_files = any(
        app_to_cli.get(action.get("app")) == "cloud-drive"
        or app_to_cli.get(names.get(action.get("app"))) == "cloud-drive"
        for event in data.get("events", ())
        if event.get("event_type") in ({"AGENT", "ENV"} if mode == "oracle" else {"ENV"})
        if (action := event.get("action"))
    )
    resolved = {(backing / path).resolve() for path in paths}
    if any(not path.is_relative_to(backing) for path in resolved):
        raise _Unavailable("scenario has an invalid filesystem backing path")
    missing = sum(not path.is_file() for path in resolved)
    if uses_files and missing:
        raise _Unavailable("scenario uses cloud-drive and its official filesystem backing files are missing")
    return {"filesystem_backing_references": len(paths), "filesystem_backing_missing": missing,
            "cloud_drive_used_by_control": uses_files}


def _jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.is_file() else []


def _trial_metrics(data, state, start):
    events_path = state / "events.jsonl"
    events = _jsonl(events_path)
    notices = _jsonl(state / "notifications.jsonl")
    environmental_ids = {event["event_id"] for event in data["events"] if event.get("event_type") == "ENV"}
    env_logged = [event for event in events if event.get("event_id") in environmental_ids]
    clocks = Counter(event.get("sim_t") for event in events if event.get("sim_t"))
    tools = Counter(f"{event.get('app')}.{event.get('fn')}" for event in events)
    tools = {tool: count for tool, count in sorted(tools.items()) if _EVENT_LABEL.fullmatch(tool)}
    final_clock = _CLOCK.read_text().strip()
    end = datetime.strptime(final_clock, _TIME_FORMAT).replace(tzinfo=timezone.utc).timestamp()
    return {"start_simulation_utc": datetime.fromtimestamp(start, timezone.utc).strftime(_TIME_FORMAT),
            "end_simulation_utc": final_clock, "simulated_elapsed_seconds": round(end - start, 3),
            "unique_logged_event_times": len(clocks), "events_logged": len(events),
            "environment_actions_logged": len(env_logged), "user_notifications": sum(
                notice.get("type") == "user_message" for notice in notices),
            "environment_notifications": sum(notice.get("type") == "env_action" for notice in notices),
            "tool_counts": tools, "event_log_sha256": sha256(events_path.read_bytes()).hexdigest()}


def _score(status, executed, fallbacks):
    judgment = status.get("judgment") or {}
    verdict = judgment.get("success")
    complete = (executed and status.get("status") in {"complete", "stopped"}
                and type(verdict) is bool and not judgment.get("inconclusive") and not fallbacks)
    result = {"status": "graded" if complete else "ungraded", "graded": complete,
              "passed": verdict if complete else None, "native_daemon_status": status.get("status"),
              "native_verdict": verdict if type(verdict) is bool else None,
              "soft_checks_without_model": fallbacks}
    if not complete:
        result["reason"] = ("upstream used its hard-only fallback for semantic checks" if fallbacks
                            else "upstream replay or judge did not produce a complete verdict")
    return result


def _wait_for_daemon(thread, log):
    thread.join(timeout=15)
    if thread.is_alive():
        raise _Unavailable("upstream daemon did not finish adjudicating")
    return json.loads((log / "daemon_status.json").read_bytes())


_COMMAND = re.compile(r"[a-z][a-z0-9-]{0,50}")
_EXCLUDED_COMMANDS = ("import", "export", "exec", "upload", "download", "login", "password", "admin", "reset")


def _describe_command(spec, *, detailed):
    """Preserve CLI encodings which a primitive type such as text cannot express."""
    parameters = {}
    for param in spec["parameters"]:
        label = param["type"] + ("" if param["required"] else "?")
        help_text = (param.get("description") or "").strip()
        if help_text and (detailed or re.search(r"JSON|YYYY-MM-DD", help_text, re.I)):
            label += " — " + help_text[:180]
        parameters[param["name"]] = label
    return {"about": str(spec["description"]).splitlines()[0] if spec["description"] else "",
            "parameters": parameters}


def command_line(app, command, params, args):
    if not (_COMMAND.fullmatch(app) and _COMMAND.fullmatch(command) and isinstance(args, dict)):
        raise ValueError("invalid CLI action")
    allowed = {p["name"]: p for p in params}
    if set(args) - allowed.keys() or {k for k, p in allowed.items() if p["required"]} - args.keys():
        raise ValueError("invalid parameters")
    argv = [app, command]
    for key, value in args.items():
        spec = allowed[key]
        option = "--" + key.replace("_", "-")
        if spec["type"] == "boolean":
            if type(value) is not bool or (not value and spec.get("default") is True):
                raise ValueError("unsupported boolean option")
            if value:
                argv.append(option)
            continue
        if type(value) in (list, dict):
            value = json.dumps(value, allow_nan=False, ensure_ascii=False)
        if type(value) not in (str, int, float) or len(str(value)) > 1600:
            raise ValueError("invalid parameter value")
        argv.append(f"{option}={value}")
    return argv


def _cli_result(argv):
    response = subprocess.run(argv, text=True, capture_output=True, timeout=30)
    if response.returncode:
        return {"application_error": response.returncode}
    try:
        return json.loads(response.stdout)
    except ValueError:
        return {"error": "tool returned no structured receipt"}


def _write_readback(app, cmd, args):
    if app != "rent-a-flat" or cmd not in {"save-apartment", "remove-saved-apartment"}:
        return False
    snapshot = _cli_result([app, "list-saved-apartments"])
    return (isinstance(snapshot, dict) and snapshot.get("status") == "success"
            and isinstance(snapshot.get("data"), dict)
            and (args["apartment_id"] in snapshot["data"]) == (cmd == "save-apartment"))


def _contact_window(action, args, result):
    """Distinguish a contacts offset window from the complete address book."""
    if action != "contacts.get-contacts" or not isinstance(result, dict):
        return None
    rows, meta = result.get("contacts"), result.get("metadata")
    if not isinstance(meta, dict) or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    bounds, total = meta.get("range"), meta.get("total")
    if (not isinstance(bounds, list) or len(bounds) != 2 or type(total) is not int
            or any(type(n) is not int for n in bounds) or not 0 <= bounds[0] <= bounds[1] <= total
            or bounds[0] != args.get("offset", 0) or bounds[1] - bounds[0] != len(rows)):
        return None
    return rows, {"range": bounds, "total": total, "next_offset": bounds[1] if bounds[1] < total else None}


def _source_window(action, args, result):
    """Keep the native offset range attached to nested row lists and indexed maps."""
    if action == "contacts.get-contacts":
        return _contact_window(action, args, result)
    if not isinstance(result, dict):
        return None
    data = result.get("data", result)
    if not isinstance(data, dict):
        return None
    for key, value in data.items():
        if not isinstance(value, (dict, list)):
            continue
        if data.keys() == {key, "range", "total"}:
            bounds, total = data["range"], data["total"]
        elif data.keys() == {key, key+"_range", "total_returned_"+key, "total_"+key}:
            bounds, total = data[key+"_range"], data["total_"+key]
            if data["total_returned_"+key] != len(value):
                return None
        else:
            continue
        if (not isinstance(bounds, list) or len(bounds) != 2 or type(total) is not int
                or any(type(n) is not int for n in bounds) or not 0 <= bounds[0] <= bounds[1] <= total
                or bounds[0] != args.get("offset", 0) or bounds[1] - bounds[0] != len(value)):
            return None
        if isinstance(value, dict):
            ids = [str(i) for i in range(*bounds)]
            if set(value) != set(ids):
                return None
            value = [value[k] for k in ids]
        if all(isinstance(row, dict) for row in value):
            return value, {"range": bounds, "total": total, "next_offset": bounds[1] if bounds[1] < total else None}
    return None


def _combine_windows(window, source, args, windows, collections):
    """An immutable view of contiguous observed pages. No background API calls."""
    rows, meta = window
    query = json.dumps([source, {k: v for k, v in args.items() if k not in ("offset", "limit")}], sort_keys=True)
    start, end = meta["range"]
    total = meta["total"]
    ranges = {}
    matching = [key for key, (signature, _) in windows.items() if signature == query]
    for identifier in reversed(matching):
        previous = windows[identifier][1]
        left, right = previous["range"]
        lo, hi = max(left, start), min(right, end)
        changed = previous["total"] != total
        if not changed and lo < hi:
            # JSON distinguishes booleans from integers even where Python equality does not.
            before = collections[identifier][0][lo - left:hi - left]
            after = rows[lo - start:hi - start]
            changed = json.dumps(before, sort_keys=True) != json.dumps(after, sort_keys=True)
        if changed:
            # Keep snapshots readable by ID, but never stitch these older pages into a later scan.
            for old in matching:
                del windows[old]
            ranges.clear()
            break
        if lo >= hi and left < right:
            ranges.setdefault((left, right), identifier)
    # A newly fetched gap can bridge two prior windows. Never concatenate across a gap.
    while rows:
        touching = [(i,j) for i,j in ranges if (j == start or i == end)
                    and max(j,end)-min(i,start) <= 5000]
        if not touching:
            break
        left, right = max(touching,key=lambda pair: pair[1]-pair[0])
        extra = collections[ranges.pop((left,right))][0]
        rows = extra + rows if right == start else rows + extra
        start, end = min(start,left), max(end,right)
        meta = dict(meta, range=[start,end], combined=True)
    missing = max((j for i,j in ranges if not i and j < start), default=0) if start else end
    meta = dict(meta, next_offset=missing if missing < total else None)
    return rows, (query, meta)


def _collection(result):
    data = result.get("data") if isinstance(result, dict) and "data" in result else result
    if isinstance(data, dict) and all(isinstance(row, dict) for row in data.values()):
        return [{**row, "record_id": key} for key, row in data.items()]
    if isinstance(data, list) and all(isinstance(row, dict) for row in data):
        return data
    return None


def _collection_snapshot(source, arguments, rows):
    return sha256(json.dumps([source, arguments, rows], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _complete_saved_collection(source, arguments, result):
    # This pinned CLI returns the whole current user's saved list as a keyed
    # map. Search with saved_only uses the same set and applies name substring matching.
    if (source != _SAVED_APARTMENTS or arguments or not isinstance(result, dict)
            or result.keys() != {"status", "data"} or result["status"] != "success"
            or not isinstance(result["data"], dict)):
        return False
    return all(isinstance(key, str) and isinstance(row, dict) and row.get("apartment_id") == key
               and isinstance(row.get("name"), str) and row["name"] and row.get("saved") is True
               for key, row in result["data"].items())


def _collection_current(ref, schemas):
    if ref["source"] not in {"rent-a-flat.search-apartments", _SAVED_APARTMENTS}:
        return False
    app, _, name = ref["source"].partition(".")
    argv = command_line(app, name, schemas[app][name]["parameters"], ref["arguments"])
    try:
        response = _cli_result(argv)
    except (subprocess.TimeoutExpired, OSError):
        return False
    if not isinstance(response, dict) or response.get("status") != "success":
        return False
    if ref["source"] == _SAVED_APARTMENTS and not (
            ref.get("complete") and _complete_saved_collection(ref["source"], ref["arguments"], response)):
        return False
    rows = _collection(response)
    return rows is not None and _collection_snapshot(ref["source"], ref["arguments"], rows) == ref["snapshot"]


def _read_error(code, message, **details):
    return {"error": message, "code": code, **details}


class _ResultReadError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.result = _read_error(code, message, **details)


def _field_choices(columns):
    fields = []
    for name in sorted(columns):
        if len(json.dumps([*fields, name], ensure_ascii=False)) <= 650:
            fields.append(name)
    return {"available_fields": fields, "available_field_count": len(columns)}


def _fits_observation(value):
    return len(json.dumps(value, ensure_ascii=False)) <= _OBSERVATION_LIMIT


def _sum_measures(values):
    if all(type(value) is int for value in values):
        return sum(values)
    # Sum the displayed decimal values before converting to the JSON number type.
    # 309 whole digits, 324 fractional digits and carry for at most 5,000 rows.
    with localcontext() as context:
        context.prec = 640
        total = sum(Decimal(str(value)) for value in values)
    number = float(total)
    if not math.isfinite(number):
        raise _ResultReadError("invalid_group", "Cannot represent the sum.")
    if total == total.to_integral_value():
        return int(total)
    return number


def _group_sum(rows, fields, option):
    """Arithmetic on an explicit projection of already observed data only."""
    if (not isinstance(option, dict) or set(option) not in (
            set(), {"delimiter", "index"}, {"delimiter", "index", "from_start"})
            or len(fields) != 2 or len(set(fields)) != 2):
        raise _ResultReadError("invalid_group", "Use fields [group, numeric measure] with group_sum {}.")
    if option and (not isinstance(option["delimiter"],str) or not 1 <= len(option["delimiter"]) <= 8
                   or type(option["index"]) is not int
                   or ("from_start" in option and (option["from_start"] is not True or option["index"] < 0))):
        raise _ResultReadError("invalid_group", "Use a short delimiter and a zero-based integer index.")
    groups = {}
    for row in rows:
        key, value = (row.get(name) for name in fields)
        if (not isinstance(key, str) or type(value) not in (int, float)
                or (type(value) is float and not math.isfinite(value))):
            raise _ResultReadError("invalid_group", "All group labels must be text and all measures numeric.")
        if option:
            try:
                key = key.split(option["delimiter"])[option["index"]].strip()
            except IndexError as exc:
                raise _ResultReadError("invalid_group", "The requested part is missing in some records.") from exc
        if not key:
            raise _ResultReadError("invalid_group", "Empty group label. Inspect source values.")
        groups.setdefault(key,[]).append(value)
    return [{fields[0]: key, fields[1]: _sum_measures(values)} for key, values in groups.items()]


def _result_page(collections, args):
    required = {"result_id", "fields", "page_index", "page_limit"}
    optional = {"where", "order_by", "descending", "page_count", "allow_fewer_pages", "group_sum"}
    if not required <= args.keys() <= required | optional:
        raise _ResultReadError("invalid_read_arguments", "Provide result_id, fields, page_index and page_limit.")
    identifier, fields = args["result_id"], args["fields"]
    index, size = args["page_index"], args["page_limit"]
    count = args.get("page_count", 1)
    allow_fewer = args.get("allow_fewer_pages", False)
    if not isinstance(identifier, str) or identifier not in collections:
        raise _ResultReadError("snapshot_unavailable", "Result snapshot unavailable. Rerun the same authorized source read before paging.")
    if (type(index) is not int or index < 0 or type(size) is not int or not 1 <= size <= 30
            or type(count) is not int or not 1 <= count <= 4 or type(allow_fewer) is not bool):
        raise _ResultReadError("invalid_page_bounds", "Use page_index >= 0, page_limit 1–30, page_count 1–4 and a boolean allow_fewer_pages.")
    rows, columns = collections[identifier]
    where, order, descending = args.get("where", {}), args.get("order_by"), args.get("descending", False)
    if (not isinstance(fields, list) or not 1 <= len(fields) <= 8
            or any(not isinstance(name, str) for name in fields) or not set(fields) <= columns):
        raise _ResultReadError("invalid_fields", "Choose 1–8 available output fields. Keep the filter, sort and offset.",
                               argument="fields", **_field_choices(columns))
    if (not isinstance(where, dict) or not where.keys() <= columns or len(where) > 4
            or any(type(value) not in {str, int, float, bool} for value in where.values())):
        raise _ResultReadError("invalid_filter", "Correct the affected where key or scalar value. Keep the other filters, sort and offset.",
                               argument="where", **_field_choices(columns))
    if "saved" in where and (type(where["saved"]) is not bool
                             or any(type(row.get("saved")) is not bool for row in rows)):
        raise _ResultReadError("invalid_filter", "Saved status must be known and boolean for the whole collection.",
                               argument="where")
    if type(descending) is not bool or (order is not None and (not isinstance(order, str) or order not in columns)):
        raise _ResultReadError("invalid_sort", "Choose an available order_by field and a boolean descending. Keep the filter and offset.",
                               argument="descending" if type(descending) is not bool else "order_by", **_field_choices(columns))
    rows = [row for row in rows if all(type(row.get(key)) is type(value) and row[key] == value
                                     for key, value in where.items())]
    group_info = {}
    if "group_sum" in args:
        option = args["group_sum"]
        grouped = _group_sum(rows, fields, option)
        if option:
            widths = Counter(1 + row[fields[0]].count(option["delimiter"]) for row in rows)
            if len(widths) > 1:
                counts = {str(n): widths[n] for n in sorted(widths)}
                # A variable prefix can split one logical key into several groups.
                # Never silently reinterpret a left index as a suffix position.
                if option["index"] > 0 and not option.get("from_start"):
                    suffix = option["index"] - min(widths)
                    details = {"suffix_index": suffix}
                    if len(counts) <= 12:
                        details["rows_by_part_count"] = counts
                    raise _ResultReadError(
                        "ambiguous_group_index",
                        "Labels have different part counts. No totals returned. Inspect raw labels. "
                        "For a stable suffix retry group_sum with a negative index (suffix_index "
                        "matches the shortest row). For a stable prefix confirm the original index "
                        "with from_start=true. Restart at page_index 0.", **details)
                group_info = {"rows_by_part_count": counts, "rows_summed": len(rows)}
        rows = grouped
        if order and order not in fields:
            raise _ResultReadError("invalid_sort", "Choose one of the two grouped fields.")
    if order is not None and rows:
        types = {type(row.get(order)) for row in rows}
        if not (types <= {int, float} or types == {str}):
            raise _ResultReadError("unsortable_field", "The sort field must be numeric or text on every matching row. Keep the filter and offset.",
                                   argument="order_by", **_field_choices(columns))
        rows.sort(key=lambda row: row[order], reverse=descending)
    start = index * size
    if index and start >= len(rows):
        raise _ResultReadError("offset_out_of_range", "Offset is outside the filtered result. Keep the query and choose a valid offset.",
                               offset=start, total=len(rows))

    def project(limit):
        return {"items": [{name: row[name] for name in fields if name in row} for row in rows[start:start + limit]],
                "total": len(rows)}

    actual = min(count, max(1, (len(rows) - start + size - 1) // size))
    for pages in range(actual, 0, -1):
        stop = start + pages * size
        result = project(pages * size)
        next_index = index + pages if stop < len(rows) else None
        if pages < actual and allow_fewer:
            result.update(page_count_returned=pages, next_page_index=next_index)
        if not _fits_observation(result):
            continue
        if pages < actual and not allow_fewer:
            return _read_error("page_batch_too_large", "Retry with fewer whole pages at the same offset. Keep fields, filter and sort.",
                               offset=start, retry={"page_index": index, "page_limit": size, "page_count": pages}), None
        page = {"index": index + pages - 1, "size": size, "next_index": next_index}
        if pages > 1:
            page["first_index"] = index
        # Only report mixed part counts if the original page still fits.
        if group_info and _fits_observation(result | group_info):
            result.update(group_info)
        return result, page

    if not _fits_observation(project(1)):
        return _read_error("record_too_large", "The first record at this offset is too large. Request fewer output fields at this offset; a smaller page will not help.",
                           offset=start, **_field_choices(columns)), None
    for smaller in range(size - 1, 0, -1):
        if start % smaller == 0 and _fits_observation(project(smaller)):
            return _read_error("page_too_large", "Use the exact retry index and size, or narrow the output fields. Keep the filter and sort.",
                               offset=start, retry={"page_index": start // smaller, "page_limit": smaller, "page_count": 1}), None
    return _read_error("page_too_large", "Request fewer output fields at the same offset. Keep the filter and sort.", offset=start), None


class _TurnJudge:
    """Give the daemon exclusive stdin ownership only while adjudicating a submitted turn."""

    def __init__(self, emit):
        self.emit = emit
        self.enabled = False
        self.failed = False
        self.calls = 0
        self.completed = Event()
        self.verdicts = []
        self.expected = 1

    def attach(self, processor, checkers):
        native = processor._judge
        if native is None or processor.nb_turns < 1:
            raise _Unavailable("native turn judge missing")
        self.expected = processor.nb_turns
        original = native.judge_turn

        def observe(turn_idx, agent_events):
            try:
                if not self.enabled or turn_idx != len(self.verdicts):
                    raise _Unavailable("out-of-sequence turn judgment")
                result = original(turn_idx, agent_events)
                self.verdicts.append(None if getattr(result, "inconclusive", False) else result.success)
                return result
            except Exception:
                self.failed = True
                raise
            finally:
                self.enabled = False
                self.completed.set()

        native._llm_checkers = checkers.build_llm_checkers(self)
        native.judge_turn = observe

    def confirms(self, passed):
        """A rejection ends the sequence immediately. A pass needs every turn."""
        return (not self.failed and type(passed) is bool
                and 0 < len(self.verdicts) <= self.expected
                and all(v is True for v in self.verdicts[:-1])
                and self.verdicts[-1] is passed
                and (not passed or len(self.verdicts) == self.expected))

    def submit(self, channel, thread, text):
        self.completed.clear()
        self.enabled = True
        channel.send_response(text)
        deadline = time.monotonic() + 540
        while thread.is_alive() and not self.completed.wait(0.1):
            if time.monotonic() >= deadline:
                raise _Unavailable("diagnostic judgment timed out")
        if not thread.is_alive():
            return
        if self.failed or not self.verdicts or self.verdicts[-1] is None:
            raise _Unavailable("diagnostic judge unavailable")
        final = len(self.verdicts) >= self.expected or not self.verdicts[-1]
        # Allow immediate successor events to reach the channel. Delayed events
        # stay on the upstream clock and may require additional wait actions.
        thread.join(timeout=10 if final else 1)
        if final and thread.is_alive():
            raise _Unavailable("daemon did not finalize the judgment")

    def __call__(self, messages):
        if self.failed or not self.enabled or self.calls >= 8:
            self.failed = True
            return None, {}
        self.calls += 1
        self.emit({"judge_request": messages})
        try:
            row = json.loads(sys.stdin.buffer.readline(64_001))
            if set(row) == {"judge_reply"} and isinstance(row["judge_reply"], str) and row["judge_reply"].strip():
                return row["judge_reply"], {}
        except (ValueError, TypeError, OSError):
            pass
        self.failed = True
        return None, {}


def _live_agent(public, channel, thread, apps, emit, max_steps=10, *, judge=None):
    if type(max_steps) is not int or not 1 <= max_steps <= MAX_DIAGNOSTIC_CALLS:
        raise ValueError("invalid native step budget")
    schemas = {}
    dispatched = set()
    collections = {}
    windows = {}
    refs = {}
    result_number = 0
    last_reply = None

    def notifications():
        return [row["content"][:500] for row in channel.read_notifications()
                if row.get("type") == "user_message" and isinstance(row.get("content"), str)
                and row["content"] != public]

    def invalidate(app=None):
        windows.clear()
        for identifier, ref in tuple(refs.items()):
            if app is None or ref["source"].partition(".")[0] == app:
                del refs[identifier], collections[identifier]

    def clock_fields():
        if not _CLOCK.is_file():
            return {}
        value = _CLOCK.read_text().strip()
        return {"simulation_utc": value} if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", value) else {}

    emit({"goal": public, "apps": sorted(apps), **clock_fields()})
    for _ in range(max_steps):
        raw = sys.stdin.buffer.readline(12_001)
        if not raw:
            return False
        if len(raw) > 12_000:
            raise _Unavailable("agent request exceeds command size")
        request = json.loads(raw)
        if (not isinstance(request, dict) or not {"name", "arguments"} <= request.keys()
                or request.keys() - {"name", "arguments", "capture_collection", "collection_guard", "fence", "scan_windows"}
                or not isinstance(request["name"], str) or not isinstance(request["arguments"], dict)):
            raise _Unavailable("invalid agent request")
        action, args = request["name"], request["arguments"]
        read_verified = verified_write = False
        app = None
        blocked = None
        page = None
        ref = None
        before = notifications() if request.get("fence") else []
        guard = request.get("collection_guard")
        if before:
            invalidate()
        current = refs.get(guard.get("id")) if isinstance(guard, dict) and isinstance(guard.get("id"), str) else None
        guard_ok = guard is None or bool(current and current["snapshot"] == guard.get("snapshot"))
        try:
            if guard is not None and guard_ok and not before:
                guard_ok = _collection_current(current, schemas)
                before = notifications()
            if before or not guard_ok:
                blocked = "request_changed" if before else "snapshot_unavailable"
                result = _read_error(blocked, "No operation ran. Reconfirm the request and refresh the source.")
            elif action == "finish":
                windows.clear()
                text = args.get("answer")
                if set(args) != {"answer"} or not isinstance(text, str) or len(text) > 1800:
                    raise ValueError("invalid user response")
                if text == last_reply:
                    result = {"duplicate_suppressed": True}
                else:
                    if judge:
                        judge.submit(channel, thread, text)
                    else:
                        channel.send_response(text)
                        thread.join(timeout=3)
                    last_reply = text
                    if not thread.is_alive():
                        return True
                    result = {"user_response_delivered": True}
            elif action == "stop":
                if args:
                    raise ValueError("stop takes no arguments")
                return False
            elif action == "read_result":
                try:
                    result, page = _result_page(collections, args)
                except _ResultReadError as error:
                    result = error.result
                read_verified = page is not None
                ref = refs.get(args["result_id"]) if read_verified else None
            elif action == "wait":
                if args:
                    raise ValueError("wait takes no arguments")
                windows.clear()
                time.sleep(4)
                result = {"waited": True}
            else:
                app = args.get("app") if action == "describe" else action.split(".", 1)[0]
                if app not in apps:
                    raise ValueError("application unavailable")
                if app not in schemas:
                    response = subprocess.check_output([app, "schema"], text=True, timeout=10)
                    schemas[app] = {row["command"]: row for row in json.loads(response)
                                    if _COMMAND.fullmatch(row["command"]) and not any(
                                        fragment in row["command"] for fragment in _EXCLUDED_COMMANDS)}
                if action == "describe":
                    if not {"app"} <= args.keys() <= {"app", "operation"}:
                        raise ValueError("describe needs an app and optionally an operation")
                    operation = args.get("operation")
                    if operation is not None:
                        if not isinstance(operation, str) or operation not in schemas[app]:
                            raise ValueError("unknown operation")
                        specs = {operation: schemas[app][operation]}
                    else:
                        specs = schemas[app]
                    result = {cmd: _describe_command(spec, detailed=operation is not None)
                              for cmd, spec in specs.items()}
                    if len(json.dumps(result)) > 3000 and operation is None:
                        result = {"operations": list(result), "hint": "Describe an individual operation for parameters."}
                else:
                    _, _, cmd = action.partition(".")
                    if cmd not in schemas[app]:
                        raise ValueError("operation unavailable")
                    argv = command_line(app, cmd, schemas[app][cmd]["parameters"], args)
                    origin = len(_jsonl(channel.events_jsonl_path))
                    signature = tuple(argv[:2] + sorted(argv[2:]))
                    if signature in dispatched:
                        result = {"duplicate_suppressed": True}
                    else:
                        try:
                            result = _cli_result(argv)
                        except (subprocess.TimeoutExpired, OSError):
                            if (app != "rent-a-flat" or cmd not in {"save-apartment", "remove-saved-apartment"}):
                                raise
                            # The request can have reached the daemon. Only
                            # the independent current state may settle it.
                            dispatched.add(signature)
                            invalidate(app)
                            verified_write = _write_readback(app, cmd, args)
                            if verified_write:
                                result = {"effect_observed_after_missing_receipt": True}
                            else:
                                result = _read_error("operation_unconfirmed", "Check the operation before resuming.")
                                blocked = "operation_unconfirmed"
                        function = schemas[app][cmd].get("oracle_function")
                        event = next((item for item in reversed(_jsonl(channel.events_jsonl_path)[origin:])
                                      if item.get("fn") == function and not item.get("event_id")), None)
                        success = not (isinstance(result, dict) and (
                            "application_error" in result or "error" in result
                            or result.get("status") in ("error", "failed")))
                        if event is not None:
                            if event.get("w") is True:
                                dispatched.add(signature)
                                invalidate(app)
                                if success and not verified_write:
                                    verified_write = _write_readback(app, cmd, args)
                                elif not success:
                                    blocked = "operation_unconfirmed"
                            elif success and event.get("w") is False:
                                read_verified = True
        except (subprocess.TimeoutExpired, OSError):
            result = {"error": "native operation could not be confirmed"}
            blocked = "operation_unconfirmed"
        except (ValueError, TypeError, subprocess.SubprocessError):
            result = {"error": "invalid or unavailable action or arguments"}
        if not thread.is_alive():
            return True
        # Only current simulator results and distinct user-facing notifications cross the boundary.
        messages = [*before, *notifications()]
        if messages:
            last_reply = None
            invalidate()
            if action == "read_result" or read_verified:
                result = _read_error("snapshot_unavailable", "A new user message invalidated the result. Recheck authorization and rerun the source read.")
                read_verified, page, ref = False, None, None
        content = json.dumps(result, ensure_ascii=False)
        window = (_source_window(action, args, result) if app is not None and read_verified
                  and request.get("scan_windows") is True else None)
        if app is not None and (window or request.get("capture_collection") is True or len(content) > _OBSERVATION_LIMIT) and read_verified:
            window = window or _contact_window(action, args, result)
            rows = window[0] if window else _collection(result)
            if rows is not None and len(rows) <= 5000:
                result_number += 1
                identifier = f"r{result_number}"
                if window and request.get("scan_windows") is True:
                    rows, windows[identifier] = _combine_windows(window, action, args, windows, collections)
                    window = rows, windows[identifier][1]
                columns = ({name for row in rows for name in row}
                           if rows else set(_EMPTY_COLLECTION_FIELDS.get(action, ())))
                complete = _complete_saved_collection(action, args, result)
                if complete and not rows:
                    columns = {"record_id", "apartment_id", "name", "saved"}
                if len(collections) == 8:
                    evicted = next(iter(collections))
                    del collections[evicted], refs[evicted]
                    windows.pop(evicted, None)
                collections[identifier] = rows, columns
                ref = {"id": identifier, "source": action, "arguments": args,
                       "snapshot": _collection_snapshot(action, args, rows)}
                if complete:
                    ref["complete"] = True
                refs[identifier] = ref
                choices = _field_choices(columns)
                content = json.dumps({"result_id": identifier, "total": len(rows), "fields": choices["available_fields"],
                                      **({"source_window": window[1]} if window else {}),
                                      "field_count": choices["available_field_count"],
                                      "hint": "Use read_result with the same query scope to read the snapshot. Specify allow_fewer_pages only if fewer whole pages are acceptable."},
                                     ensure_ascii=False)
                read_verified = False
        over_limit = len(content) > _OBSERVATION_LIMIT
        if over_limit:
            content = json.dumps(_read_error("result_too_large", "No complete result is available at this size. Retry the original read with a narrower authorized projection if supported."))
        emit({**clock_fields(), "observation": content, "truncated": over_limit,
              "messages": messages[:3], "read_verified": read_verified and not over_limit,
              "verified_write": verified_write, "blocked": blocked, "page": page,
              **({"collection": ref} if ref and not over_limit else {})})
        if blocked:
            return False
    return False


def _run_control(raw, identifier, mode, speed, work, emit=None, max_steps=10, diagnostic_judge=False):
    from gaia2_cli.app_registry import APP_TO_CLI, resolve_scenario_tools
    from gaia2_cli.daemon.channel import FileChannelAdapter
    from gaia2_cli.daemon.eventd import Gaia2EventDaemon
    from gaia2_cli.daemon.replay import replay_scenario
    from gaia2_core.judge import checkers
    from gaia2_core.loader import ScenarioLoader

    state = work / "state"
    logs = work / "private-judge"
    logs.mkdir()
    scenario = logs / "scenario.json"
    scenario.write_text(raw, encoding="utf-8")
    data = json.loads(raw)
    if data.get("metadata", {}).get("definition", {}).get("scenario_id") != identifier:
        raise _Unavailable("scenario metadata does not match the pinned row ID")
    loader = ScenarioLoader(str(scenario))
    start = loader.start_time
    if not math.isfinite(start) or start <= 0:
        raise _Unavailable("official scenario is missing its start time")
    assets = _check_backing(data, loader.app_name_to_class, APP_TO_CLI, mode)
    init = ["gaia2-init", "--scenario", str(scenario), "--state-dir", str(state)]
    if _BACKING.is_dir():
        init.extend(("--fs-backing-dir", str(_BACKING)))
    completed = subprocess.run(init, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=45)
    if completed.returncode:
        raise _Unavailable("upstream scenario state initialization failed")

    start_clock = datetime.fromtimestamp(start, timezone.utc).strftime(_TIME_FORMAT)
    _CLOCK.write_text(start_clock + "\n")
    os.environ.update(GAIA2_STATE_DIR=str(state), GAIA2_JUDGE_FINAL_TURN="1",
                      LD_PRELOAD="/faketime.so.1", FAKETIME_TIMESTAMP_FILE=str(_CLOCK),
                      FAKETIME_NO_CACHE="1", DONT_FAKE_MONOTONIC="1")
    wrote = subprocess.check_output([sys.executable, "-c", "import time; print(time.time())"], timeout=5)
    if abs(float(wrote) - start) > 1:
        raise _Unavailable("Gaia2 CLI child clock did not match the scenario start")

    comparisons = Counter()
    fallbacks = _observe_soft_fallback(checkers, comparisons)
    # Local read_result pages consume real time but create no upstream events.
    # Preserve the pinned daemon's normal 300s idle window for live agents.
    daemon = Gaia2EventDaemon(scenario_path=str(scenario), state_dir=str(state), log_dir=str(logs),
                              log_path=str(logs / "eventd.log"), poll_interval=_PAUSE,
                              faketime_path=str(_CLOCK), time_speed=speed, idle_timeout=300 if mode == "agent" else 120)
    daemon.setup()
    judge = None
    if diagnostic_judge:
        if mode != "agent":
            raise _Unavailable("diagnostic judge requires an agent scenario")
        judge = _TurnJudge(emit)
        judge.attach(daemon._processor, checkers)
    thread = Thread(target=daemon.run, daemon=True)
    thread.start()
    if mode == "agent":
        apps = set(resolve_scenario_tools(str(scenario))["tools"])
        if assets["filesystem_backing_missing"]:
            apps.discard("cloud-drive")
        channel = FileChannelAdapter(state / "notifications.jsonl", state / "agent_responses.jsonl",
                                     state / "events.jsonl")
        executed = _live_agent(loader.task, channel, thread, apps, emit, max_steps, judge=judge)
        if not executed and thread.is_alive():
            daemon.shutdown("not_submitted")
    elif mode == "oracle":
        executed = replay_scenario(str(scenario), state_dir=str(state), external_daemon=True,
                                   skip_init=True, quiet=True, time_speed=speed)
    else:
        # Independent no-action control. The text is constant and no reference
        # or expected response enters the channel.
        channel = FileChannelAdapter(state / "notifications.jsonl", state / "agent_responses.jsonl",
                                     state / "events.jsonl")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not channel.read_notifications():
            time.sleep(0.1)
        channel.send_response("This reply-only control performs no task actions.")
        executed = True
    outcome = _score(_wait_for_daemon(thread, logs), executed, len(fallbacks))
    if judge:
        outcome.update(diagnostic_judge_calls=judge.calls, judge_model_relation="same_backbone_diagnostic",
                       comparison_counts=dict(comparisons), expected_turns=judge.expected,
                       turn_verdicts=judge.verdicts)
        if outcome["graded"] and not judge.confirms(outcome["passed"]):
            outcome.update(graded=False, status="ungraded", passed=None, reason="diagnostic judge unavailable")
    return {**outcome, **_trial_metrics(data, state, start), **assets,
            "upstream_replay_completed": executed if mode == "oracle" else None,
            "scenario_sha256": sha256(raw.encode("utf-8")).hexdigest(), "private_network": True,
            "judge": "Gaia2-CLI upstream event daemon", "declared_duration_seconds": loader.duration,
            "declared_time_increment_seconds": loader.time_increment}


def main():
    identifier, mode, speed, *steps = sys.argv[1:]
    protocol = sys.stdout

    def emit(value):
        print(json.dumps(value, ensure_ascii=True, allow_nan=False), file=protocol, flush=True)

    try:
        with TemporaryDirectory(prefix="gaia2-native-") as scratch, open(os.devnull, "w") as sink:
            with redirect_stdout(sink), redirect_stderr(sink):
                raw = read_scenario(Path("/input.parquet"), identifier)
                result = _run_control(raw, identifier, mode, float(speed), Path(scratch), emit=emit,
                                      max_steps=int(steps[0]) if steps else 10,
                                      diagnostic_judge=steps[1:] == ["diagnostic-judge"])
    except _Unavailable as error:
        result = {"status": "ungraded", "graded": False, "passed": None, "reason": str(error)}
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, ImportError) as error:
        result = {"status": "ungraded", "graded": False, "passed": None,
                  "reason": f"native control stopped ({type(error).__name__})"}
    emit({"final": result} if mode == "agent" else result)


if __name__ == "__main__":
    main()
