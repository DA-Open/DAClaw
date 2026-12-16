"""Isolated AppWorld train bridge. Run only in the upstream environment, without model access."""
from importlib.metadata import version
from hashlib import file_digest
import json
from pathlib import Path
import re
import sys

TASK = "82e2fac_1"
COLUMNS = ("song_id", "title", "album_title", "genre", "duration", "release_date",
           "like_count", "review_count", "rating", "play_count")
TABLES = ("playlist_songs", "liked_songs")
LIBRARY_TABLES = ("all_library_songs",)
APPWORLD_VERSION = "0.1.3.post1"


# The isolated simulator uses -I and has no Harness dependencies installed.
# Load only the same standard-library projection module from this checkout.
if __name__ == "__main__":
    import runpy

    _view = runpy.run_path(str(Path(__file__).resolve().parents[4] / "src/harness/collection_view.py"))
    validate_view, project_rows = _view["validate_view"], _view["project_rows"]
else:
    from harness.collection_view import project_rows, validate_view


def validate(plan, *, tables=TABLES):
    return validate_view(plan, tables, ("song_id",) if tables == LIBRARY_TABLES else COLUMNS)


def project(rows, plan):
    return project_rows(rows, plan, TABLES, COLUMNS)


def _pages(listing, session):
    items = []
    for page in range(10):
        batch = listing(access_token=session, page_index=page, page_limit=20)
        items.extend(batch)
        if len(batch) < 20:
            break
    else:
        raise ValueError("listing exceeds budget")
    return items, page + 1


def query(world, plan):
    # Only the benchmark's synthetic music account is used. Its private fields stay in this process.
    api = world.apis.spotify
    local = next(row for row in world.apis.supervisor.show_account_passwords()
                 if row["account_name"] == "spotify")
    session = api.login(username=world.task.supervisor.email, password=local["password"])["access_token"]
    if plan["table"] == "all_library_songs":
        direct, direct_pages = _pages(api.show_song_library, session)
        albums, album_pages = _pages(api.show_album_library, session)
        playlists, playlist_pages = _pages(api.show_playlist_library, session)
        ids = {item["song_id"] for item in direct}
        ids.update(song for item in [*albums, *playlists] for song in item["song_ids"])
        rows = [{"song_id": song} for song in sorted(ids)]
        return {"count": len(rows), "records": project_rows(rows, plan, LIBRARY_TABLES, ("song_id",)),
                "pages": direct_pages + album_pages + playlist_pages}
    listing = api.show_playlist_library if plan["table"] == "playlist_songs" else api.show_liked_songs
    items, pages = _pages(listing, session)
    if plan["table"] == "playlist_songs":
        ids = sorted({i for item in items for i in item["song_ids"]})
        if len(ids) > 300:
            raise ValueError("song read budget exceeded")
        rows = [api.show_song(song_id=i) for i in ids]
    else:
        rows = items
    return {"count": len(rows), "records": project(rows, plan), "pages": pages}


def emit(data):
    print(json.dumps(data, ensure_ascii=True), flush=True)


def request():
    line = sys.stdin.buffer.readline(4097)
    if not line or len(line) > 4096:
        raise ValueError("invalid input")
    return json.loads(line)


def _state(name, task):
    run = Path("experiments/outputs") / name / "tasks" / task
    folder = run / "dbs"
    hashes = {}
    for path in sorted(folder.iterdir()):
        if not path.is_file() or path.resolve() != Path.cwd() / path:
            raise ValueError("invalid AppWorld state file")
        with path.open("rb") as stream:
            hashes[path.name] = file_digest(stream, "sha256").hexdigest()
    if not {"supervisor.jsonl", "spotify.jsonl"} <= hashes.keys():
        raise ValueError("missing persisted AppWorld databases")
    return run / "dara-submission.json", hashes


def session(name, task=None):
    from appworld import AppWorld, load_task_ids
    dynamic = task is not None
    task = task if dynamic else TASK
    if task not in load_task_ids("dev" if dynamic else "train"):
        raise ValueError("wrong split")
    runtime_version = version("appworld")
    if dynamic and runtime_version != APPWORLD_VERSION:
        raise ValueError("unexpected AppWorld runtime version")
    with AppWorld(task_id=task, experiment_name=name, load_ground_truth=False) as world:
        if world.task.ground_truth is not None:
            raise RuntimeError("judge information loaded")
        tables = LIBRARY_TABLES if dynamic else TABLES
        public = {"instruction": world.task.instruction, "version": runtime_version,
                  "tables": tables, "columns": ("song_id",) if dynamic else COLUMNS,
                  "db_version": str(world.task.db_version)}
        emit(public | {"task": task} if dynamic else public)
        plan = validate(request(), tables=tables)
        emit(query(world, plan))
        answer = request()
        if not isinstance(answer, str) or not 1 <= len(answer) <= 256:
            raise ValueError("invalid answer")
        world.apis.supervisor.complete_task(answer=answer, status="success")
        current = world.apis.supervisor.show_active_task()
        if current["status"] != "success" or dynamic and current.get("answer") != answer:
            raise RuntimeError("simulator did not accept submission")
        # Persist the state resulting from the typed API calls. No model text is executed.
        world.execute("pass")
        if not dynamic:
            emit({"submitted": True, "task": task, "experiment": name})
    if dynamic:
        receipt, hashes = _state(name, task)
        with receipt.open("x", encoding="utf-8") as stream:
            json.dump({"task": task, "experiment": name, "answer": answer, "dbs_sha256": hashes}, stream)
        emit({"submitted": True, "task": task, "experiment": name})


def grade(name, task=None):
    from appworld.evaluator import evaluate_task
    runtime_version = version("appworld")
    binding = {}
    if task is not None:
        from appworld import load_task_ids

        if runtime_version != APPWORLD_VERSION or task not in load_task_ids("dev"):
            raise ValueError("invalid native grade task")
        expected = request()
        receipt, hashes = _state(name, task)
        if not isinstance(expected, dict) or set(expected) != {"answer"}:
            raise ValueError("invalid expected submission")
        binding = {"task": task, "experiment": name, "answer": expected["answer"]}
        if (receipt.resolve() != Path.cwd() / receipt
                or json.loads(receipt.read_bytes()) != binding | {"dbs_sha256": hashes}):
            raise ValueError("AppWorld native submission binding mismatch")
    result = evaluate_task(task_id=task if task is not None else TASK, experiment_name=name, suppress_errors=True)
    if task is not None and _state(name, task)[1] != hashes:
        raise ValueError("AppWorld grading changed the bound simulator state")
    if not result.num_tests:
        raise ValueError("no criteria")
    emit({"judge": "appworld.evaluator.evaluate_task", "version": runtime_version,
          "passed": bool(result.success), "criteria": result.num_tests, "passed_criteria": result.pass_count}
         | binding)


if __name__ == "__main__":
    mode, experiment, *tasks = sys.argv[1:]
    if not re.fullmatch(r"dara-h6-[0-9a-f]{32}", experiment):
        raise ValueError("invalid experiment")
    if tasks and (len(tasks) != 1 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", tasks[0])):
        raise ValueError("invalid task")
    try:
        {"solve": session, "grade": grade}[mode](experiment, *tasks)
    except Exception as exc:
        emit({"error_type": type(exc).__name__})
        sys.exit(1)
