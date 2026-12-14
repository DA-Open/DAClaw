"""Isolated AppWorld train bridge. Run only in the upstream environment, without model access."""
from importlib.metadata import version
import json
import re
import sys

TASK = "82e2fac_1"
COLUMNS = ("song_id", "title", "album_title", "genre", "duration", "release_date",
           "like_count", "review_count", "rating", "play_count")
TABLES = ("playlist_songs", "liked_songs")


# The isolated simulator uses -I and has no Harness dependencies installed.
# Load only the same standard-library projection module from this checkout.
if __name__ == "__main__":
    from pathlib import Path
    import runpy

    _view = runpy.run_path(str(Path(__file__).resolve().parents[4] / "src/harness/collection_view.py"))
    validate_view, project_rows = _view["validate_view"], _view["project_rows"]
else:
    from harness.collection_view import project_rows, validate_view


def validate(plan):
    return validate_view(plan, TABLES, COLUMNS)


def project(rows, plan):
    return project_rows(rows, plan, TABLES, COLUMNS)


def query(world, plan):
    # Only the benchmark's synthetic music account is used. Its private fields stay in this process.
    api = world.apis.spotify
    local = next(row for row in world.apis.supervisor.show_account_passwords()
                 if row["account_name"] == "spotify")
    session = api.login(username=world.task.supervisor.email, password=local["password"])["access_token"]
    listing = api.show_playlist_library if plan["table"] == "playlist_songs" else api.show_liked_songs
    items = []
    for page in range(10):
        batch = listing(access_token=session, page_index=page, page_limit=20)
        items.extend(batch)
        if len(batch) < 20:
            break
    else:
        raise ValueError("listing exceeds budget")
    if plan["table"] == "playlist_songs":
        ids = sorted({i for item in items for i in item["song_ids"]})
        if len(ids) > 300:
            raise ValueError("song read budget exceeded")
        rows = [api.show_song(song_id=i) for i in ids]
    else:
        rows = items
    return {"count": len(rows), "records": project(rows, plan), "pages": page + 1}


def emit(data):
    print(json.dumps(data, ensure_ascii=True), flush=True)


def request():
    line = sys.stdin.buffer.readline(4097)
    if not line or len(line) > 4096:
        raise ValueError("invalid input")
    return json.loads(line)


def session(name):
    from appworld import AppWorld, load_task_ids
    if TASK not in load_task_ids("train"):
        raise ValueError("wrong split")
    with AppWorld(task_id=TASK, experiment_name=name, load_ground_truth=False) as world:
        if world.task.ground_truth is not None:
            raise RuntimeError("judge information loaded")
        emit({"instruction": world.task.instruction, "version": version("appworld"),
              "tables": TABLES, "columns": COLUMNS, "db_version": str(world.task.db_version)})
        plan = validate(request())
        emit(query(world, plan))
        answer = request()
        if not isinstance(answer, str) or not 1 <= len(answer) <= 256:
            raise ValueError("invalid answer")
        world.apis.supervisor.complete_task(answer=answer, status="success")
        if world.apis.supervisor.show_active_task()["status"] != "success":
            raise RuntimeError("simulator did not accept submission")
        # Persist the state resulting from the typed API calls. No model text is executed.
        world.execute("pass")
        emit({"submitted": True, "task": TASK, "experiment": name})


def grade(name):
    from appworld.evaluator import evaluate_task
    result = evaluate_task(task_id=TASK, experiment_name=name, suppress_errors=True)
    if not result.num_tests:
        raise ValueError("no criteria")
    emit({"judge": "appworld.evaluator.evaluate_task", "version": version("appworld"),
          "passed": bool(result.success), "criteria": result.num_tests, "passed_criteria": result.pass_count})


if __name__ == "__main__":
    mode, experiment = sys.argv[1:]
    if not re.fullmatch(r"dara-h6-[0-9a-f]{32}", experiment):
        raise ValueError("invalid experiment")
    try:
        {"solve": session, "grade": grade}[mode](experiment)
    except Exception as exc:
        emit({"error_type": type(exc).__name__})
        sys.exit(1)
