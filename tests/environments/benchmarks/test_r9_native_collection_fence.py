"""Check the connector's actual wire, snapshot fencing and unknown-effect path."""
from io import BytesIO
import json
import subprocess
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import gaia2_native_worker as worker


@pytest.mark.parametrize("mode", ["fresh", "changed", "revised", "ack_lost", "ack_lost_unsettled"])
def test_native_writer_refences_snapshot_and_reads_back_only_once(monkeypatch, mode):
    source_args = {"number_of_bedrooms": 2}
    initial = {"a": {"apartment_id": "a", "price": 5, "bedrooms": 2}}
    snapshot = worker._collection_snapshot("rent-a-flat.search-apartments", source_args,
                                            worker._collection({"data": initial}))
    token = {"id": "r1", "snapshot": snapshot}
    requests = [
        {"name": "rent-a-flat.search-apartments", "arguments": source_args, "capture_collection": True, "fence": True},
        {"name": "read_result", "arguments": {"result_id": "r1", "fields": ["apartment_id", "price", "bedrooms"],
                                              "page_index": 0, "page_limit": 2}},
        {"name": "rent-a-flat.save-apartment", "arguments": {"apartment_id": "a"},
         "collection_guard": token, "fence": True},
    ]
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=BytesIO(
        b"".join(json.dumps(request).encode() + b"\n" for request in requests))))
    schema = [
        {"command": "search-apartments", "description": "", "oracle_function": "search",
         "parameters": [{"name": "number_of_bedrooms", "type": "integer", "required": False}]},
        {"command": "save-apartment", "description": "", "oracle_function": "save",
         "parameters": [{"name": "apartment_id", "type": "text", "required": True}]},
    ]
    monkeypatch.setattr(worker.subprocess, "check_output", lambda *_args, **_kw: json.dumps(schema))
    events, observed, calls, saved = [], [], [], set()
    monkeypatch.setattr(worker, "_jsonl", lambda _: list(events))
    notifications = 0

    def read_notifications():
        nonlocal notifications
        notifications += 1
        if mode == "revised" and notifications == 4:
            return [{"type": "user_message", "content": "Save a different property instead."}]
        return []

    def execute(argv):
        command = argv[1]
        calls.append(command)
        if command == "search-apartments":
            events.append({"fn": "search", "w": False})
            value = ({"a": {**initial["a"], "price": 99}} if mode == "changed" and calls.count(command) > 1 else initial)
            return {"status": "success", "data": value}
        if command == "save-apartment":
            if mode != "ack_lost_unsettled":
                saved.add("a")
                events.append({"fn": "save", "w": True})
            if mode.startswith("ack_lost"):
                raise subprocess.TimeoutExpired(argv, 1)
            return {"status": "success", "data": {}}
        assert command == "list-saved-apartments"
        return {"status": "success", "data": {key: {} for key in saved}}

    monkeypatch.setattr(worker, "_cli_result", execute)
    channel = SimpleNamespace(events_jsonl_path="fixture", read_notifications=read_notifications)
    worker._live_agent("Public request", channel, SimpleNamespace(is_alive=lambda: True), {"rent-a-flat"}, observed.append)
    assert observed[1]["collection"]["snapshot"] == observed[2]["collection"]["snapshot"] == snapshot
    assert calls.count("save-apartment") == (0 if mode in {"changed", "revised"} else 1)
    assert calls.count("list-saved-apartments") == (0 if mode in {"changed", "revised"} else 1)
    if mode == "changed":
        assert observed[-1]["blocked"] == "snapshot_unavailable" and not saved
    elif mode == "revised":
        assert observed[-1]["blocked"] == "request_changed" and not saved
    elif mode == "ack_lost_unsettled":
        assert observed[-1]["blocked"] == "operation_unconfirmed" and not saved
    else:
        assert observed[-1]["verified_write"] and saved == {"a"}
