from contextlib import asynccontextmanager, nullcontext
import ctypes
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

from environments.benchmarks.harness_product import appworld_actions, appworld_trial, local_appworld
from environments.benchmarks.harness_product.probes import appworld_actions as native_actions
from environments.benchmarks.harness_product.probes import appworld_trial as native
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime.models import ScriptedModelAdapter, result_step


@pytest.mark.asyncio
async def test_dynamic_task_uses_selected_id_for_solve_and_independent_grade(tmp_path, monkeypatch):
    monkeypatch.setattr(local_appworld, "_verified_task", lambda *args: None)
    monkeypatch.setattr(local_appworld, "_grader_inputs", lambda *args: nullcontext())
    for key in ("OPENAI_API_KEY", "OPENAI_OFFICIAL_KEY"):
        monkeypatch.delenv(key, raising=False)
    task = "abcd123_2"
    runs = []
    calls = []
    out = tmp_path / "out"
    out.mkdir()

    @asynccontextmanager
    async def bridge(root, mode, experiment, *, task, **kwargs):
        runs.append((mode, task, experiment))
        replies = iter([
            {"task": task, "instruction": "How many unique Spotify songs?", "tables": ["all_library_songs"],
             "columns": ["song_id"], "version": "0.1.3.post1"},
            {"count": 4, "records": [{"song_id": 1}], "pages": 3},
            {"task": task, "experiment": experiment, "submitted": True},
        ] if mode == "solve" else [
            {"task": task, "experiment": experiment, "answer": "4", "judge": local_appworld.JUDGE,
             "version": "0.1.3.post1", "passed": True, "criteria": 1, "passed_criteria": 1},
        ])

        async def exchange(value=None):
            return next(replies)

        yield exchange

    monkeypatch.setattr(appworld_trial, "bridge", bridge)

    async def ask(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return json.dumps({"table": "all_library_songs", "fields": ["song_id"], "order_by": "song_id",
                               "descending": False, "limit": 1})
        return "4"

    submission = await local_appworld.solve(tmp_path, out, ask, task)
    score = await local_appworld.grade(tmp_path, out, task)
    assert submission == out / "submission.json" and len(calls) == 2
    assert "count" in calls[1] and score["judge"] == local_appworld.JUDGE and score["passed"]
    assert runs[0][1:] == runs[1][1:] and runs[0][1] == task
    receipt = json.loads(submission.read_text())
    receipt["answer"] = "5"
    submission.write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="binding"):
        await local_appworld.grade(tmp_path, out, task)


def _blocked_rename(winerror):
    error = PermissionError("synthetic permission or sharing error")
    if winerror is not None:
        error.winerror = winerror
    return error


@pytest.mark.parametrize("winerror", [5, 32])
def test_prepare_releases_only_admin_pinned_original_scripts(tmp_path, monkeypatch, winerror, caplog):
    caplog.set_level("INFO", logger=local_appworld.__name__)
    folder, admin = tmp_path / "bank/appworld", tmp_path / "administrator"
    task = "abcd123_2"
    next_task = "abcd124_2"
    prefix = f"data/tasks/{task}"
    scheme = {
        "data/version.txt": b"0.1.0",
        "data/datasets/dev.txt": f"{task}\n{next_task}".encode(),
        "data/base_dbs/spotify.jsonl": b"{}",
        f"{prefix}/specs.json": json.dumps({
            "instruction": "How many distinct songs are there in my Spotify song library, album library and all playlists?"
        }).encode(),
        f"{prefix}/dbs/spotify.jsonl": b"{}",
        f"{prefix}/ground_truth/evaluation.py": b"raise AssertionError('must never be executed during preparation')",
        f"{prefix}/ground_truth/required_apps.json": b'["spotify"]',
        **{f"data/api_docs/standard/{app}.json": b"{}" for app in native_actions.APPS},
    }
    scheme.update({name.replace(task, next_task): data for name, data in scheme.items()
                   if name.startswith(prefix + "/")})
    for name, data in scheme.items():
        target = (admin if "/ground_truth/" in name else folder) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    manifest = admin / "pins.json"
    raw = json.dumps({"data_version": "0.1.0", "files": {k: sha256(v).hexdigest() for k, v in scheme.items()}}).encode()
    manifest.write_bytes(raw)
    monkeypatch.setenv(local_appworld.GRADER_ENV, str(manifest))
    monkeypatch.setenv(local_appworld.PIN_ENV, sha256(raw).hexdigest())
    scorer = f"{prefix}/ground_truth/evaluation.py"
    rogue = folder / scorer
    rogue.parent.mkdir()
    rogue.write_bytes(b"raise AssertionError('untrusted')")
    with pytest.raises(ValueError, match="unauthorized"):
        local_appworld.prepare(folder.parent, (task,))
    rogue.unlink()
    rogue.parent.rmdir()

    attempted = {}
    waits = []
    rename = Path.rename

    def temporarily_blocked(path, target):
        move = path, target
        attempted[move] = attempted.get(move, 0) + 1
        if attempted[move] == 1:
            assert path.is_dir() and not target.exists()
            raise _blocked_rename(winerror)
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", temporarily_blocked)
    monkeypatch.setattr(local_appworld, "sleep", waits.append)
    local_appworld.prepare(folder.parent, (task, next_task))
    next_live = folder / scorer.replace(task, next_task)
    assert not rogue.exists()
    with local_appworld._grader_inputs(folder.parent, task):
        assert rogue.read_bytes() == scheme[scorer]
        assert not next_live.exists()
    assert not rogue.exists()
    with local_appworld._grader_inputs(folder.parent, next_task):
        assert not rogue.exists()
        assert next_live.is_file()
    assert not next_live.exists()
    assert not rogue.exists()
    assert len(attempted) == len(waits) == 5 and set(attempted.values()) == {2}
    assert [r.args for r in caplog.records if r.name == local_appworld.__name__] == [
        (phase, 1, winerror) for phase in ("prepare", "grade", "restore", "grade", "restore")
    ]
    local_appworld._action_inputs(folder.parent, task)
    catalog = folder / "data/api_docs/standard/spotify.json"
    catalog.write_bytes(b'{"unapproved":"operation"}')
    with pytest.raises(ValueError, match="SHA256"):
        local_appworld._action_inputs(folder.parent, task)
    (folder / f"{prefix}/dbs/spotify.jsonl").write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA256"):
        local_appworld._verified_task(folder.parent, task)


def _grader_directories(root, monkeypatch):
    prepared = root / "prepared"
    live = root / "live"
    prefix = "task/ground_truth"
    source, target = prepared / prefix, live / prefix
    source.mkdir(parents=True)
    target.parent.mkdir(parents=True)
    (source / "pinned").write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(local_appworld, "_verified_task", lambda *_: (live, prepared, prefix))
    return source, target


@pytest.mark.parametrize(("winerror", "restore", "attempts"), [
    (5, False, 5), (32, True, 5), (3, False, 1), (None, False, 1),
])
def test_grader_input_move_stops_after_retry_budget_or_propagates_other_errors(
    tmp_path, monkeypatch, winerror, restore, attempts,
):
    source, target = _grader_directories(tmp_path, monkeypatch)
    blocked, untouched = (target, source) if restore else (source, target)
    rename = Path.rename
    error = _blocked_rename(winerror)
    calls, waits = [], []

    def refuse(path, destination):
        if path != blocked:
            return rename(path, destination)
        calls.append(destination)
        raise error

    monkeypatch.setattr(Path, "rename", refuse)
    monkeypatch.setattr(local_appworld, "sleep", waits.append)
    with pytest.raises(PermissionError) as failure:
        with local_appworld._grader_inputs(tmp_path, "synthetic"):
            assert restore
    assert failure.value is error
    assert calls == [untouched] * attempts and len(waits) == attempts - 1
    assert (blocked / "pinned").is_file() and not untouched.exists()


@pytest.mark.parametrize("already_exists", [False, True])
def test_grader_input_move_refuses_existing_destinations(tmp_path, monkeypatch, already_exists):
    source, target = _grader_directories(tmp_path, monkeypatch)
    calls = []

    def blocked(path, destination):
        calls.append(destination)
        raise _blocked_rename(5)

    def add_destination(delay):
        target.mkdir()

    if already_exists:
        target.mkdir()
    monkeypatch.setattr(Path, "rename", blocked)
    monkeypatch.setattr(local_appworld, "sleep", add_destination)
    with pytest.raises(FileExistsError):
        with local_appworld._grader_inputs(tmp_path, "synthetic"):
            pytest.fail("grading must not start")
    assert calls == ([] if already_exists else [target])
    assert (source / "pinned").is_file() and not list(target.iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
def test_grader_input_move_retries_real_windows_directory_handle(tmp_path, monkeypatch):
    source, target = _grader_directories(tmp_path, monkeypatch)
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    generic_read, share_read_write, open_existing, backup_semantics = 0x80000000, 3, 3, 0x02000000
    handle = kernel.CreateFileW(str(source), generic_read, share_read_write, None, open_existing, backup_semantics, None)
    assert handle not in (None, ctypes.c_void_p(-1).value)

    def release(delay):
        nonlocal handle
        assert handle is not None and kernel.CloseHandle(handle)
        handle = None

    try:
        with pytest.raises(PermissionError) as blocked:
            source.rename(target)
        assert blocked.value.winerror in {5, 32}
        monkeypatch.setattr(local_appworld, "sleep", release)
        with local_appworld._grader_inputs(tmp_path, "synthetic"):
            assert not source.exists() and (target / "pinned").is_file()
    finally:
        if handle is not None:
            kernel.CloseHandle(handle)
    assert handle is None and (source / "pinned").is_file() and not target.exists()


def test_native_count_uses_all_three_collections_and_deduplicates():
    def listing(*rows):
        return lambda **kwargs: list(rows)

    api = SimpleNamespace(login=lambda **kwargs: {"access_token": "synthetic-internal"},
                          show_song_library=listing({"song_id": 12}, {"song_id": 21}),
                          show_album_library=listing({"song_ids": [12, 21, 28]}),
                          show_playlist_library=listing({"song_ids": [28, 12, 35]}))
    world = SimpleNamespace(
        task=SimpleNamespace(supervisor=SimpleNamespace(email="synthetic@example.invalid")),
        apis=SimpleNamespace(spotify=api, supervisor=SimpleNamespace(
            show_account_passwords=lambda: [{"account_name": "spotify", "password": "synthetic"}])),
    )
    plan = native.validate({"table": "all_library_songs", "fields": ["song_id"], "order_by": "song_id",
                            "descending": False, "limit": 2}, tables=native.LIBRARY_TABLES)
    assert native.query(world, plan) == {"count": 4, "records": [{"song_id": 12}, {"song_id": 21}], "pages": 3}


def test_native_grader_requires_bound_experiment_state_before_upstream_score(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    task, name = "abcd123_2", "dara-h6-" + "a" * 32
    dbs = tmp_path / "experiments/outputs" / name / "tasks" / task / "dbs"
    dbs.mkdir(parents=True)
    for app in ("spotify", "supervisor"):
        (dbs / f"{app}.jsonl").write_bytes(b"synthetic state")
    receipt, hashes = native._state(name, task)
    receipt.write_text(json.dumps({"task": task, "experiment": name, "answer": "7", "dbs_sha256": hashes}))
    appworld = ModuleType("appworld")
    evaluator = ModuleType("appworld.evaluator")
    calls = []
    appworld.load_task_ids = lambda split: (task,) if split == "dev" else ()

    def evaluate(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(success=False, num_tests=2, pass_count=1)

    evaluator.evaluate_task = evaluate
    monkeypatch.setitem(sys.modules, "appworld", appworld)
    monkeypatch.setitem(sys.modules, "appworld.evaluator", evaluator)
    monkeypatch.setattr(native, "version", lambda package: native.APPWORLD_VERSION)
    monkeypatch.setattr(native, "request", lambda: {"answer": "7"})
    emitted = []
    monkeypatch.setattr(native, "emit", emitted.append)
    native.grade(name, task)
    assert emitted[0]["passed"] is False and calls == [
        {"task_id": task, "experiment_name": name, "suppress_errors": True},
    ]
    (dbs / "supervisor.jsonl").write_bytes(b"changed")
    with pytest.raises(ValueError, match="binding"):
        native.grade(name, task)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_local_actions_use_product_worker_for_two_apps_and_seal_state(tmp_path, monkeypatch):
    for key in ("OPENAI_API_KEY", "OPENAI_OFFICIAL_KEY"):
        monkeypatch.delenv(key, raising=False)
    bank = tmp_path / "bank"
    out = tmp_path / "out"
    appworld = bank / "appworld"
    (appworld / "data/datasets").mkdir(parents=True)
    (appworld / "data/datasets/dev.txt").write_text("synthetic\n")
    out.mkdir()
    (out / "run.json").write_text(json.dumps({"task": "synthetic", "suite": "appworld", "max_calls": 24}))
    monkeypatch.setattr(local_appworld, "_action_inputs", lambda *args: None)
    monkeypatch.setattr(local_appworld, "_grader_inputs", lambda *args: nullcontext())

    def parameter(name):
        return {"name": name, "type": "string", "required": True}

    catalog = {"simple_note.show_note": [parameter("note_id")],
               "file_system.create_file": [parameter("file_path"), parameter("content"), parameter("access_token")]}
    monkeypatch.setattr(appworld_actions, "tools", lambda folder: catalog)
    native_calls = []
    files, contents, sessions, readbacks = {}, {}, {}, []

    def create_file(file_path, content, overwrite, access_token):
        assert overwrite is False and access_token == "local-session"
        files[file_path] = content

    def show_file(file_path, access_token):
        assert access_token == "local-session"
        readbacks.append(file_path)
        return {"content": files[file_path]}

    simulator = SimpleNamespace(
        task=SimpleNamespace(supervisor=SimpleNamespace(email="test@example.invalid")),
        apis=SimpleNamespace(
            simple_note=SimpleNamespace(show_note=lambda note_id: {"content": "copied"}),
            file_system=SimpleNamespace(create_file=create_file, show_file=show_file,
                                       login=lambda **kwargs: {"access_token": "local-session"}),
            supervisor=SimpleNamespace(show_account_passwords=lambda: [
                {"account_name": "file_system", "password": "synthetic"}]),
        ),
    )

    @asynccontextmanager
    async def bridge(root, mode, experiment, *, scenario=None, scratch=None):
        split, task, budget = scenario
        assert (split, task, budget) == ("dev", "synthetic", "24")
        assert scratch.is_dir() and scratch.is_relative_to(out)
        dbs = root / "appworld/experiments/outputs" / experiment / "tasks" / task / "dbs"

        async def exchange(action=None):
            if mode == "grade":
                native_calls.append("grade")
                assert (dbs / "file_system.jsonl").read_text() == "copied"
                return {"judge": local_appworld.JUDGE, "version": native.APPWORLD_VERSION,
                        "passed": True, "criteria": 1, "passed_criteria": 1}
            if action is None:
                return {"goal": "Copy the note to a file.", "apps": ["simple_note", "file_system"],
                        "version": native.APPWORLD_VERSION}
            name = action["name"]
            native_calls.append(name)
            if name in catalog:
                result = native_actions.dispatch(simulator, name, catalog[name], action["arguments"],
                                                 sessions, contents, {})
                return native_actions.observation(result, read_verified=name not in native_actions.WRITES)
            assert name == "finish"
            dbs.mkdir(parents=True)
            (dbs / "supervisor.jsonl").write_text("submitted")
            (dbs / "file_system.jsonl").write_text(files["/copy.txt"])
            return {"submitted": True, "task": task, "experiment": experiment}

        yield exchange

    actions = [
        {"name": "simple_note.show_note", "arguments": {"note_id": 3}},
        {"name": "file_system.create_file", "arguments": {"file_path": "/copy.txt", "content": {"ref": "r1"}}},
        {"name": "finish", "arguments": {"answer": ""}},
    ]

    @asynccontextmanager
    async def model(limit):
        assert limit == 24
        yield RecordingModel(ScriptedModelAdapter([result_step(json.dumps(action)) for action in actions]), limit, ())

    monkeypatch.setattr(appworld_actions, "bridge", bridge)
    monkeypatch.setattr(appworld_actions, "formal_model", model)
    result = await local_appworld.solve_actions(bank, out, "synthetic", 24)
    assert result["status"] == "submitted" and result["task"] == "synthetic" and result["model_calls"] == 3
    assert len({step["task_id"] for step in result["steps"]}) == 3
    assert native_calls == [item["name"] for item in actions]
    assert readbacks == ["/copy.txt"]
    assert not list((appworld / "experiments/outputs").iterdir())
    assert (await local_appworld.grade_actions(bank, out, "synthetic"))["passed"] is True
    state = out / "simulator/tasks/synthetic/dbs/file_system.jsonl"
    state.write_text("changed")
    with pytest.raises(ValueError, match="binding"):
        await local_appworld.grade_actions(bank, out, "synthetic")
    assert native_calls.count("grade") == 1
