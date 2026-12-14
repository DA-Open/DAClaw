"""Gaia2 official daemon/replay bridge. Runs only inside the native sandbox."""

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time

if __package__:
    from .gaia2_native_data import read_scenario
else:
    from gaia2_native_data import read_scenario

_CLOCK = Path("/tmp/faketime.rc")
_BACKING = Path("/assets")
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_EVENT_LABEL = re.compile(r"[A-Za-z0-9_.-]{1,120}")
_PAUSE = 0.5


class _Unavailable(ValueError):
    pass


def _observe_soft_fallback(checkers):
    original = checkers.soft_compare
    fallbacks = []

    def observe(*args, **kwargs):
        result = original(*args, **kwargs)
        if result[1] == "no LLM, hard-only":
            fallbacks.append(True)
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


def _collection(result):
    data = result.get("data") if isinstance(result, dict) and "data" in result else result
    if isinstance(data, dict) and data and all(isinstance(row, dict) for row in data.values()):
        return [{"record_id": key, **row} for key, row in data.items()]
    if isinstance(data, list) and data and all(isinstance(row, dict) for row in data):
        return data
    return None


def _result_page(collections, args):
    required = {"result_id", "fields", "page_index", "page_limit"}
    if not required <= args.keys() <= required | {"where", "order_by", "descending", "page_count"}:
        raise ValueError("a result page needs result_id, fields, page_index and page_limit")
    identifier, fields = args["result_id"], args["fields"]
    index, size = args["page_index"], args["page_limit"]
    count = args.get("page_count", 1)
    if (not isinstance(identifier, str) or identifier not in collections or type(index) is not int or index < 0
            or type(size) is not int or not 1 <= size <= 30 or not isinstance(fields, list)
            or not 1 <= len(fields) <= 8 or any(not isinstance(key, str) for key in fields)
            or type(count) is not int or not 1 <= count <= 4):
        raise ValueError("invalid result page bounds")
    rows, columns = collections[identifier]
    where, order, descending = args.get("where", {}), args.get("order_by"), args.get("descending", False)
    if (not set(fields) <= columns or not isinstance(where, dict) or not where.keys() <= columns
            or len(where) > 4 or any(type(value) not in {str, int, float, bool} for value in where.values())
            or type(descending) is not bool or (order is not None and (not isinstance(order, str) or order not in columns))):
        raise ValueError("invalid cached collection projection")
    rows = [row for row in rows if all(type(row.get(key)) is type(value) and row[key] == value
                                     for key, value in where.items())]
    if order is not None and rows:
        types = {type(row.get(order)) for row in rows}
        if not (types <= {int, float} or types == {str}):
            raise ValueError("sort requires one consistently typed scalar field across matching rows")
        rows.sort(key=lambda row: row[order], reverse=descending)
    if index and index * size >= len(rows):
        raise ValueError("choose a valid page")
    start = index * size
    last = max(index, min(index + count - 1, (len(rows) - 1) // size))
    stop = (last + 1) * size
    items = [{name: row[name] for name in fields if name in row} for row in rows[start:stop]]
    result = {"items": items, "total": len(rows)}
    if len(json.dumps(result, ensure_ascii=False)) > 3200:
        return {"hint": "Use fewer fields, a smaller page_limit, or fewer pages."}, None
    page = {"index": last, "size": size, "next_index": last + 1 if stop < len(rows) else None}
    if last != index:
        page["first_index"] = index
    return result, page


def _live_agent(public, channel, thread, apps, emit):
    schemas = {}
    dispatched = set()
    collections = {}
    collection_apps = {}
    result_number = 0
    last_reply = None
    emit({"goal": public, "apps": sorted(apps)})
    for _ in range(10):
        raw = sys.stdin.buffer.readline(12_001)
        if not raw:
            return False
        if len(raw) > 12_000:
            raise _Unavailable("agent request exceeds command size")
        request = json.loads(raw)
        if (not isinstance(request, dict) or set(request) != {"name", "arguments"}
                or not isinstance(request["name"], str) or not isinstance(request["arguments"], dict)):
            raise _Unavailable("invalid agent request")
        action, args = request["name"], request["arguments"]
        read_verified = verified_write = False
        app = None
        blocked = None
        page = None
        try:
            if action == "finish":
                text = args.get("answer")
                if set(args) != {"answer"} or not isinstance(text, str) or len(text) > 1800:
                    raise ValueError("invalid user response")
                if text == last_reply:
                    result = {"duplicate_suppressed": True}
                else:
                    channel.send_response(text)
                    last_reply = text
                    thread.join(timeout=3)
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
                except ValueError as error:
                    result = {"error": str(error)}
                read_verified = page is not None
            elif action == "wait":
                if args:
                    raise ValueError("wait takes no arguments")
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
                    result = {cmd: {"about": str(spec["description"]).splitlines()[0] if spec["description"] else "",
                                    "parameters": {p["name"]: p["type"] + ("" if p["required"] else "?")
                                                   for p in spec["parameters"]}}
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
                        result = _cli_result(argv)
                        function = schemas[app][cmd].get("oracle_function")
                        event = next((item for item in reversed(_jsonl(channel.events_jsonl_path)[origin:])
                                      if item.get("fn") == function and not item.get("event_id")), None)
                        success = not (isinstance(result, dict) and (
                            "application_error" in result or "error" in result
                            or result.get("status") in ("error", "failed")))
                        if event is not None:
                            if event.get("w") is True:
                                dispatched.add(signature)
                                for identifier, owner in tuple(collection_apps.items()):
                                    if owner == app:
                                        del collections[identifier], collection_apps[identifier]
                                if success:
                                    verified_write = _write_readback(app, cmd, args)
                                else:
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
        notifications = [row["content"][:500] for row in channel.read_notifications()
                         if row.get("type") == "user_message" and isinstance(row.get("content"), str)
                         and row["content"] != public]
        if notifications:
            last_reply = None
            collections.clear()
            collection_apps.clear()
        content = json.dumps(result, ensure_ascii=False)
        if app is not None and len(content) > 3200 and read_verified:
            rows = _collection(result)
            if rows is not None and len(rows) <= 5000:
                result_number += 1
                identifier = f"r{result_number}"
                columns = {name for row in rows for name in row}
                if len(collections) == 8:
                    evicted = next(iter(collections))
                    del collections[evicted], collection_apps[evicted]
                collections[identifier] = rows, columns
                collection_apps[identifier] = app
                content = json.dumps({"result_id": identifier, "total": len(rows), "fields": sorted(columns),
                                      "hint": "Use read_result to read the saved observation."}, ensure_ascii=False)
                read_verified = False
        emit({"observation": content[:3200], "truncated": len(content) > 3200,
              "messages": notifications[:3], "read_verified": read_verified and len(content) <= 3200,
              "verified_write": verified_write, "blocked": blocked, "page": page})
        if blocked:
            return False
    return False


def _run_control(raw, identifier, mode, speed, work, emit=None):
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

    fallbacks = _observe_soft_fallback(checkers)
    daemon = Gaia2EventDaemon(scenario_path=str(scenario), state_dir=str(state), log_dir=str(logs),
                              log_path=str(logs / "eventd.log"), poll_interval=_PAUSE,
                              faketime_path=str(_CLOCK), time_speed=speed, idle_timeout=120)
    daemon.setup()
    thread = Thread(target=daemon.run, daemon=True)
    thread.start()
    if mode == "agent":
        apps = set(resolve_scenario_tools(str(scenario))["tools"])
        if assets["filesystem_backing_missing"]:
            apps.discard("cloud-drive")
        channel = FileChannelAdapter(state / "notifications.jsonl", state / "agent_responses.jsonl",
                                     state / "events.jsonl")
        executed = _live_agent(loader.task, channel, thread, apps, emit)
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
    return {**outcome, **_trial_metrics(data, state, start), **assets,
            "upstream_replay_completed": executed if mode == "oracle" else None,
            "scenario_sha256": sha256(raw.encode("utf-8")).hexdigest(), "private_network": True,
            "judge": "Gaia2-CLI upstream event daemon", "declared_duration_seconds": loader.duration,
            "declared_time_increment_seconds": loader.time_increment}


def main():
    identifier, mode, speed = sys.argv[1:]
    protocol = sys.stdout

    def emit(value):
        print(json.dumps(value, ensure_ascii=True, allow_nan=False), file=protocol, flush=True)

    try:
        with TemporaryDirectory(prefix="gaia2-native-") as scratch, open(os.devnull, "w") as sink:
            with redirect_stdout(sink), redirect_stderr(sink):
                raw = read_scenario(Path("/input.parquet"), identifier)
                result = _run_control(raw, identifier, mode, float(speed), Path(scratch), emit=emit)
    except _Unavailable as error:
        result = {"status": "ungraded", "graded": False, "passed": None, "reason": str(error)}
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, ImportError) as error:
        result = {"status": "ungraded", "graded": False, "passed": None,
                  "reason": f"native control stopped ({type(error).__name__})"}
    emit({"final": result} if mode == "agent" else result)


if __name__ == "__main__":
    main()
