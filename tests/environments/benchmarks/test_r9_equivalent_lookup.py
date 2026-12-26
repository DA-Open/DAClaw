"""Equivalent named reads have to prove the same scope before a dependent write."""
from contextlib import asynccontextmanager
from dataclasses import replace
from io import BytesIO
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import gaia2_native_product as gaia
from environments.benchmarks.harness_product import gaia2_native_worker as worker
from environments.benchmarks.harness_product.product import RecordingModel
from harness.action_planner import Action, CollectionRef, CompletionCheck, Observation, Page, RequiredGoal, Step
from harness.cross_app import CollectionLookup
from harness.runtime.models import ScriptedModelAdapter, result_step


def page(ref, index, rows, total, *, size=1, **arguments):
    args = {"result_id": ref.id, "fields": ["id", "name"], **arguments}
    boundary = Page(index, size, index + 1 if (index + 1) * size < total else None)
    return Step(Action("read_result", args), Observation("", page=boundary, read_verified=True,
        collection=ref, data={"items": rows, "total": total}))


def opened(ref):
    return Step(Action(ref.source, ref.arguments), Observation("", collection=ref))


@pytest.mark.parametrize("domain,contains", [("favorites", True), ("documents", False)])
@pytest.mark.parametrize("fault", [None, "wrong_scope", "uncertified", "filtered", "gap", "missing_field",
                                     "different_revision", "wrong_id", "duplicate", "overlap", "new_request",
                                     "refresh", "different_total", "mixed_order", "blocked"])
def test_shared_lookup_equivalence_is_bounded(domain, contains, fault):
    source, direct, update = f"{domain}.list", f"{domain}.find", f"{domain}.remove"
    expected = "Target A"
    scope = {"folder": "current"}
    check = CompletionCheck("intent1", (
        RequiredGoal("find", "Identify the requested record", "read", direct, scope | {"name": expected},
                     identify=("id", "name", expected), lookup_from=CollectionLookup(source, scope, contains)),
        RequiredGoal("write", "Remove the requested record", "write", update, {}, ("find",),
                     selected_from="find", selected_arg="id"),
    ))
    ref = CollectionRef("r", "v1", source, scope, True)
    if fault == "wrong_scope":
        ref = replace(ref, arguments={"folder": "archive"})
    if fault == "uncertified":
        ref = replace(ref, complete=False)
    first = {"id": "one", "name": expected}
    second = {"id": "two", "name": "Other" if contains else "Target A copy"}
    if fault == "duplicate":
        second["name"] = "Target A copy" if contains else "TARGET A"
    p1 = page(ref, 0, [first], 3 if fault == "different_total" else 2)
    p2 = page(replace(ref, snapshot="v2") if fault == "different_revision" else ref, 1, [second], 2)
    if fault == "filtered":
        p2 = page(ref, 0, [first], 1, where={"name": expected})
    if fault == "wrong_id":
        p2 = page(ref, 1, [second], 2, result_id="other")
    if fault == "missing_field":
        p2 = page(ref, 1, [{"id": "two"}], 2, fields=["id"])
    if fault == "mixed_order":
        p2 = page(ref, 1, [second], 2, order_by="id")
    if fault == "blocked":
        p2 = replace(p2, observation=replace(p2.observation, blocked="request_changed"))
    history = (opened(ref), p2) if fault == "gap" else (opened(ref), p1, p2)
    if fault == "overlap":
        history += (page(ref, 0, [{**first, "name": "Conflicting"}], 2),)
    if fault == "refresh":
        history += (opened(replace(ref, id="fresh", snapshot="v2")),)
    if fault == "new_request":
        check = check.revise("intent2", check.goals, history, reason="user changed the request")
    write = Action(update, {"id": "one"})
    assert check.permits_write(write, history) is (fault is None)
    if fault is None:
        assert check.comparison_guard(write, history) == ref
        assert json.loads(gaia._public_progress(check, history))[0]["verified_id"] == "one"
        assert gaia._write_rejection(check, Action(update, {"id": "two"}), history) == "id_mismatch"
        assert gaia._write_rejection(check, Action(update, {"wrong": "two"}), history) == "argument_shape"
        assert gaia._write_rejection(check, write, ()) == "missing_prerequisite"
        assert not check.permits_write(Action(update, {"id": "two"}), history)
        assert not check.permits_write(Action(update, {"id": "one", "folder": "archive"}), history)
        after = replace(ref, snapshot="v2", id="after")
        committed = (*history, Step(write, Observation("", verified_write=True)), opened(after), page(after, 0, [second], 1))
        assert check.verdict(committed) == "complete"
        assert not check.permits_write(write, committed)
        wrong_write = Step(Action(update, {"id": "two"}), Observation("", verified_write=True))
        after_wrong_write = (*history, wrong_write, opened(after), page(after, 0, [second], 1))
        assert not check.permits_write(write, after_wrong_write)
    elif fault == "duplicate":
        assert "verified_id" not in gaia._public_progress(check, history)
        assert "one exact match" in check.write_hint(write, history)


@pytest.mark.parametrize("latest", ["direct", "list"])
def test_a_later_complete_check_can_disprove_uniqueness(latest):
    lookup = CollectionLookup("docs.list", {})
    check = CompletionCheck("request", (
        RequiredGoal("find", "Find memo", "read", "docs.find", {"name": "Memo"},
                     identify=("id", "name", "Memo"), lookup_from=lookup),
        RequiredGoal("remove", "Remove memo", "write", "docs.remove", {}, ("find",),
                     selected_from="find", selected_arg="id"),
    ))
    ref = CollectionRef("r1", "snapshot", lookup.source, {}, True)
    matches = [{"id": "a", "name": "Memo"}, {"id": "b", "name": "Memo"}]
    direct = Step(Action("docs.find", {"name": "Memo"}), Observation("", read_verified=True,
        data={"data": matches if latest == "direct" else matches[:1]}))
    listing = (opened(ref), page(ref, 0, matches if latest == "list" else matches[:1],
                                2 if latest == "list" else 1, size=2))
    history = (*listing, direct) if latest == "direct" else (direct, *listing)
    assert check.permits_write(Action("docs.remove", {"id": "a"}), history[:-1])
    assert not check.permits_write(Action("docs.remove", {"id": "a"}), history)


@pytest.mark.parametrize("changed", [False, True])
def test_native_full_list_certificate_is_refreshed_before_removal(monkeypatch, changed):
    app, list_cmd, remove_cmd = "rent-a-flat", "list-saved-apartments", "remove-saved-apartment"
    source = f"{app}.{list_cmd}"
    saved = {"old": {"apartment_id": "old", "name": "Cedar Court", "saved": True}}
    version = worker._collection_snapshot(source, {}, worker._collection({"data": saved}))
    actions = [
        {"name": source, "arguments": {}, "capture_collection": True, "fence": True},
        {"name": "read_result", "arguments": {"result_id": "r1", "fields": ["apartment_id", "name"],
                                             "page_index": 0, "page_limit": 2}},
        {"name": f"{app}.{remove_cmd}", "arguments": {"apartment_id": "old"},
         "collection_guard": {"id": "r1", "snapshot": version}, "fence": True},
    ]
    stream = b"".join(json.dumps(row).encode() + b"\n" for row in actions)
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=BytesIO(stream)))
    schema = [{"command": list_cmd, "description": "", "oracle_function": "list", "parameters": []},
              {"command": remove_cmd, "description": "", "oracle_function": "remove", "parameters": [
                  {"name": "apartment_id", "type": "text", "required": True}]}]
    monkeypatch.setattr(worker.subprocess, "check_output", lambda *_args, **_kw: json.dumps(schema))
    events, calls, observed = [], [], []
    monkeypatch.setattr(worker, "_jsonl", lambda _: list(events))

    def execute(argv):
        command = argv[1]
        calls.append(command)
        if command == remove_cmd:
            saved.pop("old")
            events.append({"fn": "remove", "w": True})
            return {"status": "success"}
        assert command == list_cmd
        events.append({"fn": "list", "w": False})
        rows = saved if not changed or len(calls) == 1 else {"old": {**saved["old"], "name": "Renamed"}}
        return {"status": "success", "data": rows}

    monkeypatch.setattr(worker, "_cli_result", execute)
    channel = SimpleNamespace(events_jsonl_path="fixture", read_notifications=lambda: [])
    worker._live_agent("Public request", channel, SimpleNamespace(is_alive=lambda: True), {app}, observed.append)
    assert observed[1]["collection"]["complete"] is True
    assert observed[1]["collection"] == observed[2]["collection"]
    assert not observed[1]["read_verified"] and observed[2]["read_verified"]
    if changed:
        assert calls == [list_cmd, list_cmd] and observed[3]["blocked"] == "snapshot_unavailable"
        assert saved
    else:
        assert calls == [list_cmd, list_cmd, remove_cmd, list_cmd] and observed[3]["verified_write"]
        assert not saved


@pytest.mark.parametrize("fault", ["paged_source", "missing_membership", "wrong_id", "wrong_source", "wrong_args"])
def test_native_cannot_certify_a_similar_view(fault):
    source, args = "rent-a-flat.list-saved-apartments", {}
    result = {"status": "success", "data": {"old": {"apartment_id": "old", "name": "Cedar", "saved": True}}}
    if fault == "paged_source":
        result["next_page"] = 2
    if fault == "missing_membership":
        result["data"]["old"]["saved"] = False
    if fault == "wrong_id":
        result["data"]["old"]["apartment_id"] = "other"
    if fault == "wrong_source":
        source = "rent-a-flat.list-all-apartments"
    if fault == "wrong_args":
        args["folder"] = "archive"
    assert not worker._complete_saved_collection(source, args, result)


@pytest.mark.asyncio
async def test_alternate_path_runs_through_the_worker_within_ten_decisions(monkeypatch, tmp_path):
    public = "Remove the Cedar Court apartment from my saved list and then add the cheapest two-bedroom apartment."
    listed = CollectionRef("r1", "listed-version", gaia._RENT_LIST, {}, True)
    eligible = CollectionRef("r2", "search-version", gaia._RENT_QUERY, {"number_of_bedrooms": 2})
    saved = {"old"}
    calls = []

    def action(name, **args):
        return result_step(json.dumps({"name": name, "arguments": args}))

    decisions = [action(gaia._RENT_LIST),
                 action("read_result", result_id="r1", fields=["apartment_id", "name"], page_index=0, page_limit=3),
                 action(gaia._RENT_REMOVE, apartment_id="old"),
                 action(gaia._RENT_QUERY, **eligible.arguments),
                 action("read_result", result_id="r2", fields=["apartment_id", "price", "bedrooms", "saved"],
                        where={"saved": False}, page_index=0, page_limit=2),
                 action(gaia._RENT_SAVE, apartment_id="new"), action("finish", answer="Done")]
    adapter = RecordingModel(ScriptedModelAdapter(decisions), 10, ())

    @asynccontextmanager
    async def model(*_):
        yield adapter

    async def spawn(*_, **__):
        return SimpleNamespace(stdin=SimpleNamespace(close=lambda: None), returncode=0)

    async def receive(_):
        return {"goal": public, "apps": ["rent-a-flat"]}

    def wire(payload, *, read=False, written=False, ref=None, paging=None):
        return {"observation": json.dumps(payload), "read_verified": read, "verified_write": written,
                "page": paging, "messages": [], "blocked": None, "truncated": False,
                **({"collection": vars(ref)} if ref else {})}

    async def send(_, selected, **controls):
        name, args = selected.name, selected.arguments
        calls.append(name)
        if name in {gaia._RENT_LIST, gaia._RENT_QUERY}:
            ref = listed if name == gaia._RENT_LIST else eligible
            assert controls == {"capture_collection": True, "fence": True}
            return wire({"result_id": ref.id}, ref=ref)
        if name == "read_result":
            ref = listed if args["result_id"] == "r1" else eligible
            rows = ([{"apartment_id": "old", "name": "Cedar Court"}] if ref == listed else
                    [{"apartment_id": "expensive", "price": 120, "bedrooms": 2, "saved": False},
                     {"apartment_id": "existing", "price": 50, "bedrooms": 2, "saved": True},
                     {"apartment_id": "new", "price": 100, "bedrooms": 2, "saved": False}])
            data, boundary = worker._result_page({ref.id: (rows, set(rows[0]))}, args)
            return wire(data, read=True, ref=ref, paging=boundary)
        if name == "finish":
            return {"final": {"native_daemon_status": "complete",
                              "tool_counts": {"AgentUserInterface.send_message_to_user": 1}}}
        if name == gaia._RENT_REMOVE:
            assert controls["collection_guard"] == {"id": listed.id, "snapshot": listed.snapshot}
            saved.remove(args["apartment_id"])
        elif name == gaia._RENT_SAVE:
            assert controls["collection_guard"] == {"id": eligible.id, "snapshot": eligible.snapshot}
            saved.add(args["apartment_id"])
        else:
            pytest.fail(f"unexpected action {name}")
        assert controls["fence"]
        return wire({"status": "success"}, written=True)

    for name, implementation in {"formal_model": model, "native_launch": lambda *_: ([], {}),
                                 "_receive": receive, "_send": send}.items():
        monkeypatch.setattr(gaia, name, implementation)
    monkeypatch.setattr(gaia.asyncio, "create_subprocess_exec", spawn)
    path = tmp_path / "run"
    await gaia.solve(tmp_path, path, "fixture", "fixture", None, None, "/python", 10, bind_public_comparisons=True)
    report = json.loads((path / "run.json").read_bytes())
    assert report["status"] == "submitted" and report["completion"] == "complete"
    assert report["model_calls"] == 7 and all(row["state"] == "verified" for row in report["required_goals"])
    projection = report["steps"][1]["lookup_projection"]
    assert projection == {"unfiltered": True, "identity_fields": ["apartment_id", "name"]}
    assert saved == {"new"} and calls.count(gaia._RENT_LIST) == calls.count(gaia._RENT_QUERY) == 1


def test_lookup_progress_tracks_only_complete_unfiltered_current_collections():
    goal = RequiredGoal("named", "Locate property", "read", "rent.find", {"name": "Target"},
                        identify=("id", "name", "Target"), lookup_from=CollectionLookup("rent.saved", {}))
    check = CompletionCheck("lookup", (goal,))
    ref = CollectionRef("old", "v1", "rent.saved", {}, True)
    row = {"id": "first", "name": "Other"}
    history = (opened(ref), page(ref, 0, [row], 2))
    progress = json.loads(gaia._public_progress(check, history))[0]
    assert progress["coverage_gap"] == {"result_id": "old", "fields": ["id", "name"],
                                         "first_unread_page": 1, "page_limit": 1}
    filtered = page(ref, 0, [row], 2, where={"saved": True})
    assert "coverage_gap" not in gaia._public_progress(check, (opened(ref), filtered))
    newer = opened(replace(ref, id="new", snapshot="v2"))
    assert "coverage_gap" not in gaia._public_progress(check, (*history, newer))
    incomplete = opened(replace(ref, complete=False))
    assert "result_id" not in gaia._public_progress(check, (*history, incomplete))


@pytest.mark.parametrize("case", ["cheaper_saved", "all_saved", "unfiltered", "missing_field", "wrong_source"])
def test_rental_comparison_requires_a_verified_unsaved_selection(case):
    bound, _, _, _ = gaia.bind_public_request(
        "Remove the Harbor Court apartment from my saved list and then add the cheapest two-bedroom apartment.",
        ["rent-a-flat"])
    scan, save = bound.goals[2:]
    check = CompletionCheck("request", (replace(scan, after=()), save))
    source, expected = scan.collection_from
    ref = CollectionRef("r1", "version", source, {} if case == "wrong_source" else expected)
    rows = [{"apartment_id": "old", "price": 1, "saved": True, "bedrooms": 2},
            {"apartment_id": "new", "price": 2, "saved": case == "all_saved", "bedrooms": 2}]
    args = {"result_id": ref.id, "page_index": 0, "page_limit": 10, **scan.arguments}
    if case == "unfiltered":
        args.pop("where")
    if case == "missing_field":
        args["fields"] = ["price", "apartment_id", "bedrooms"]
    payload, info = worker._result_page({ref.id: (rows, set(rows[0]))}, args)
    history = (opened(ref), Step(Action("read_result", args), Observation(
        "", collection=ref, page=Page(**info), read_verified=True, data=payload)))
    assert not check.permits_write(Action(save.action, {"apartment_id": "old"}), history)
    assert check.permits_write(Action(save.action, {"apartment_id": "new"}), history) == (case == "cheaper_saved")
    assert check.verdict(history) == ("no_match" if case == "all_saved" else "incomplete")
    if case == "wrong_source":
        assert json.loads(gaia._public_progress(check, history))[0]["source_mismatch"]["required_arguments"] == expected
