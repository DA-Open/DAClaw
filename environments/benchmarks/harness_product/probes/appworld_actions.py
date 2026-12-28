"""Typed calls into an isolated AppWorld simulation. No upstream ground truth during play."""
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import re
import sys

# Only approved synthetic applications. Never expose login, private accounts or admin APIs.
APPS = ("spotify", "simple_note", "file_system", "todoist", "phone")
WRITES = {"file_system.create_directory", "file_system.create_file", "simple_note.create_note",
          "todoist.create_task", "todoist.create_project", "spotify.create_playlist",
          "spotify.add_song_to_playlist", "phone.create_alarm"}
READS = {"directory_exists", "file_exists", "get_current_time"}


def tools(root):
    entries = {}
    for app in APPS:
        specs = json.loads((root / (app + ".json")).read_bytes())
        for key, spec in specs.items():
            name = app + "." + key
            if not re.fullmatch("[a-z][a-z0-9_]+", key):
                continue
            if any(x in key for x in ("private", "account", "password", "payment", "profile")):
                continue
            if name not in WRITES and not (spec["method"] == "GET" and (
                    key.startswith(("show_", "search_")) or key in READS)):
                continue
            entries[name] = spec["parameters"]
    return entries


def arguments(name, params, args):
    allowed = {p["name"] for p in params} - {"access_token", "overwrite"}
    required = {p["name"] for p in params if p["required"]} - {"access_token"}
    if not isinstance(args, dict) or not required <= args.keys() <= allowed:
        raise ValueError("unexpected arguments")
    if name == "file_system.create_file":
        return dict(args, overwrite=False)
    return dict(args)


def run_api(world, name, params, args, sessions):
    app, key = name.split(".")
    api = getattr(world.apis, app)
    kwargs = arguments(name, params, args)
    if any(p["name"] == "access_token" for p in params):
        if app not in sessions:
            local = next(row for row in world.apis.supervisor.show_account_passwords()
                         if row["account_name"] == app)
            sessions[app] = api.login(username=world.task.supervisor.email,
                                      password=local["password"])["access_token"]
        kwargs["access_token"] = sessions[app]
    return getattr(api, key)(**kwargs)


def emit(value):
    print(json.dumps(value, ensure_ascii=True, allow_nan=False), flush=True)


def resolved_content(name, args, contents):
    # Large simulated documents remain in this one task. Only the owner of
    # this process can refer back to an observed content field.
    if name in {"file_system.create_file", "simple_note.create_note"}:
        content = args.get("content")
        if isinstance(content, dict):
            if set(content) != {"ref"} or content["ref"] not in contents:
                return None
            return dict(args, content=contents[content["ref"]])
    return args


def apply_action(world, name, params, args, sessions, contents):
    args = resolved_content(name, args, contents)
    if args is None:
        return {"not_executed": "unknown content reference"}
    defaults = {p["name"]: p.get("default") for p in params}
    fields = args.get("fields")
    if "fields" in args:
        if (not {"page_index", "page_limit"} <= defaults.keys() or name in WRITES
                or not isinstance(fields, list) or not 1 <= len(fields) <= 8
                or any(not isinstance(field, str) or not re.fullmatch(r"[a-zA-Z0-9_]{1,64}", field)
                       for field in fields)):
            raise ValueError("invalid result field projection")
        args = {key: value for key, value in args.items() if key != "fields"}
    result = run_api(world, name, params, args, sessions)
    if isinstance(result, list) and {"page_index", "page_limit"} <= defaults.keys():
        index = args.get("page_index", defaults["page_index"])
        size = args.get("page_limit", defaults["page_limit"])
        if type(index) is int and type(size) is int and size > 0:
            available = {key for row in result if isinstance(row, dict) for key in row}
            if fields and result and not set(fields) <= available:
                return {"read_error": "unknown projected fields", "available_fields": sorted(available)}
            items = ([{key: row[key] for key in fields if key in row} if isinstance(row, dict) else row
                      for row in result] if fields else result)
            return {"items": items, "available_fields": sorted(available),
                    "page_index": index, "page_limit": size,
                    "next_page_to_check": index + 1 if len(result) == size else None}
    if name in {"simple_note.show_note", "file_system.show_file"} and isinstance(result.get("content"), str):
        content = result["content"]
        ref = next((ref for ref, saved in contents.items() if saved == content), None)
        if ref is None:
            ref = "r" + str(len(contents) + 1)
            contents[ref] = content
        public = {key: value for key, value in result.items() if key != "content"}
        return dict(public, content_ref=ref, characters=len(content), preview=content[:160])
    if name == "file_system.create_file":
        saved = world.apis.file_system.show_file(file_path=args["file_path"], access_token=sessions["file_system"])
        if saved.get("content") != args.get("content", ""):
            raise RuntimeError("unconfirmed file content")
        return {"verified": True, "path": args["file_path"]}
    return result


def dispatch(world, name, params, args, sessions, contents, written):
    expanded = resolved_content(name, args, contents)
    if expanded is None:
        return {"not_executed": "unknown content reference"}
    if "page_count" in expanded:
        if name in WRITES or not {"page_index", "page_limit"} <= {p["name"] for p in params}:
            raise ValueError("page batching is only available on paginated reads")
        count = expanded["page_count"]
        if type(count) is not int or not 1 <= count <= 4:
            raise ValueError("invalid page count")
        request = {key: value for key, value in expanded.items() if key != "page_count"}
        combined = None
        for _ in range(count):
            page = apply_action(world, name, params, request, sessions, contents)
            if not isinstance(page, dict) or "next_page_to_check" not in page:
                return page if combined is None else combined
            first = page["page_index"] if combined is None else combined["first_page_index"]
            items = page["items"] if combined is None else combined["items"] + page["items"]
            candidate = {**page, "items": items, "first_page_index": first}
            if len(json.dumps(candidate, ensure_ascii=False, allow_nan=False)) > 3000:
                return page if combined is None else combined
            combined = candidate
            if page["next_page_to_check"] is None:
                break
            request["page_index"] = page["next_page_to_check"]
        return combined
    if name not in WRITES:
        return apply_action(world, name, params, expanded, sessions, contents)
    key = sha256(json.dumps([name, expanded], sort_keys=True, allow_nan=False).encode()).hexdigest()
    if key in written:
        return {"duplicate_suppressed": True, "prior_result": written[key]}
    result = apply_action(world, name, params, expanded, sessions, contents)
    written[key] = result
    return result


def observation(result, *, read_verified=False):
    text = json.dumps(result, ensure_ascii=False, allow_nan=False)
    if len(text) > 3000:
        return {"observation": json.dumps({"too_large": True, "hint": "use a lower page_limit or narrower filters"})}
    report = {"observation": text}
    if isinstance(result, dict) and {"items", "page_index", "page_limit", "next_page_to_check"} <= result.keys():
        report["page"] = {"index": result["page_index"], "size": result["page_limit"],
                          "next_index": result["next_page_to_check"]}
        if "first_page_index" in result:
            report["page"]["first_index"] = result["first_page_index"]
    if isinstance(result, dict) and result.get("verified") is True:
        report["verified_write"] = True
    if read_verified and not (isinstance(result, dict) and {"read_error", "not_executed"} & result.keys()):
        report["read_verified"] = True
    return report


def read_rejection(name, error):
    """AppWorld's native Requester uses plain Exception for rejected HTTP requests."""
    if name in WRITES:
        return None
    if isinstance(error, (ValueError, TypeError)):
        return {"read_error": type(error).__name__}
    match = re.match(r"^Response status code is (4[0-9]{2}):\n", str(error)) if type(error) is Exception else None
    if match:
        return {"read_error": "application rejected the request", "http_status": int(match[1]),
                "hint": "Check the tool parameters and paging bounds."}
    return None


def play(task, experiment, limit):
    from appworld import AppWorld
    catalog = tools(Path("data/api_docs/standard"))
    sessions = {}
    contents = {}
    written = {}
    with AppWorld(task_id=task, experiment_name=experiment, load_ground_truth=False) as world:
        if world.task.ground_truth is not None:
            raise RuntimeError("unexpected judge data")
        emit({"goal": world.task.instruction, "apps": APPS, "version": version("appworld")})
        for _ in range(limit):
            data = json.loads(sys.stdin.buffer.readline(12000))
            name, args = data["name"], data["arguments"]
            if name == "stop" and args == {}:
                emit({"stopped": True})
                return
            if name == "finish":
                if (set(args) != {"answer"} or not isinstance(args["answer"], str)
                        or len(args["answer"]) > 2000):
                    raise ValueError("invalid answer")
                world.apis.supervisor.complete_task(answer=args["answer"], status="success")
                if world.apis.supervisor.show_active_task()["status"] != "success":
                    raise RuntimeError("unconfirmed submission")
                world.execute("pass")
                emit({"submitted": True, "task": task, "experiment": experiment})
                return
            if name not in catalog:
                raise ValueError("operation unavailable")
            try:
                result = dispatch(world, name, catalog[name], args, sessions, contents, written)
            except Exception as exc:
                result = read_rejection(name, exc)
                if result is None:
                    raise
            emit(observation(result, read_verified=name not in WRITES))


def _batch_cell(app, method, args, request, schema):
    """One typed interpreter cell. The planner supplies every argument, never source code."""
    items = request.get("each")
    if app in {"supervisor", "api_docs"} or method in {"login", "logout"}:
        return None
    if not isinstance(items, list) or not 1 <= len(items) <= 32:
        return None
    if set(request) - {"app", "method", "arguments", "each", "select"}:
        return None
    params = {p["name"]: p["required"] for p in schema["parameters"]}
    required = {key for key, needed in params.items() if needed}
    calls, seen = [], set()
    for item in items:
        if not isinstance(item, dict) or not item or args.keys() & item.keys():
            return None
        values = args | item
        key = json.dumps(values, sort_keys=True)
        if key in seen or not required <= values.keys() <= params.keys():
            return None
        seen.add(key)
        calls.append(values)
    select = request.get("select", [])
    if "select" in request:
        fields = (schema.get("response_schemas") or {}).get("success")
        if (not isinstance(select, list) or not select or not isinstance(fields, dict)
                or not all(isinstance(k, str) and k in fields for k in select)):
            return None
    # A native exception stops the loop. Completed calls are retained by AppWorld.
    cell = (f"for _params in {calls!r}:\n"
            f"    _receipt = apis.{app}.{method}(**_params)\n")
    if select:
        cell += (f"    if isinstance(_receipt, dict) and all(_k in _receipt for _k in {select!r}):\n"
                 f"        _receipt = {{_k: _receipt[_k] for _k in {select!r}}}\n")
    return cell + "    print(_receipt)"


def play_official(task, name, limit):
    """Expose every documented public method in a clean synthetic world, never arbitrary Python."""
    from appworld import AppWorld

    catalog = {(p.stem, method): schema for p in Path("data/api_docs/standard").glob("*.json")
               for method, schema in json.loads(p.read_bytes()).items()
               if all(re.fullmatch("[a-z][a-z_0-9]*", part) for part in (p.stem, method))}
    with AppWorld(task_id=task, experiment_name=name, load_ground_truth=False) as world:
        if world.task.ground_truth is not None:
            raise RuntimeError("unexpected ground truth")
        emit({"goal": world.task.instruction, "supervisor": json.loads(
            Path(f"data/tasks/{task}/specs.json").read_bytes())["supervisor"],
              "version": version("appworld"), "methods": len(catalog)})
        for _ in range(limit):
            request = json.loads(sys.stdin.buffer.readline(65536))
            if request == {"_end_of_budget": True}:
                emit({"stopped": True})
                break
            app, method, args = request.get("app"), request.get("method"), request.get("arguments")
            if (not isinstance(app, str) or not isinstance(method, str)
                    or (app, method) not in catalog or not isinstance(args, dict)):
                emit({"result": "Expected a documented app, method and arguments object.", "completed": False,
                      "method": None})
                continue
            cell = f"print(apis.{app}.{method}(**{args!r}))"
            if "each" in request:
                cell = _batch_cell(app, method, args, request, catalog[app, method])
                if not cell:
                    emit({"result": "Batch rejected before execution. Check the documented keys, unique rows, "
                          "response fields and batch size.", "completed": False, "method": None, "api_requests": 0})
                    continue
            before = len(world.requester.requests)
            result = world.execute(cell)
            count = len(world.requester.requests) - before
            done = world.task_completed()
            emit({"result": result, "completed": done, "method": f"{app}.{method}", "api_requests": count})
            if done:
                break


def grade(task, name):
    from appworld.evaluator import evaluate_task
    result = evaluate_task(task_id=task, experiment_name=name, suppress_errors=True)
    if not result.num_tests:
        raise ValueError("no evaluation criteria")
    emit({"judge": "appworld.evaluator.evaluate_task", "version": version("appworld"),
          "criteria": result.num_tests, "passed_criteria": result.pass_count, "passed": bool(result.success)})


def main():
    from appworld import load_task_ids
    mode, name, split, task, budget = sys.argv[1:]
    if (not re.fullmatch(r"dara-action-[0-9a-f]{32}", name) or split not in {"train", "dev"}
            or task not in load_task_ids(split) or not 1 <= int(budget) <= 60):
        raise ValueError("invalid task")
    if mode == "solve":
        play(task, name, int(budget))
    elif mode == "official":
        play_official(task, name, int(budget))
    elif mode == "grade":
        grade(task, name)
    else:
        raise ValueError("unknown phase")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        emit({"error_type": type(exc).__name__})
        sys.exit(1)
