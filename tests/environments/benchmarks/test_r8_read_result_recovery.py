"""Verify suggestion semantics and isolation of cached Gaia2 results."""

from io import BytesIO
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import gaia2_native_worker as worker


def _collection(count=34, width=500):
    rows = [{"id": number, "score": number, "active": number % 2 == 0, "notes": "中" * width}
            for number in range(count)]
    return {"r1": (rows, set(rows[0]))}


def _args(**overrides):
    return {"result_id": "r1", "fields": ["id", "notes"], "page_index": 0, "page_limit": 2,
            "where": {"active": True}, "order_by": "score", "descending": True, **overrides}


@pytest.mark.parametrize(("change", "code", "argument"), [
    ({"fields": ["unknown"]}, "invalid_fields", "fields"),
    ({"where": {"unknown": True}}, "invalid_filter", "where"),
    ({"order_by": "unknown"}, "invalid_sort", "order_by"),
    ({"order_by": "active"}, "unsortable_field", "order_by"),
])
def test_name_errors_keep_the_other_query_parameters(change, code, argument):
    rows = _collection()
    request = _args(**change)
    before = json.dumps(request, sort_keys=True)
    with pytest.raises(worker._ResultReadError) as error:
        worker._result_page(rows, request)
    assert error.value.result["code"] == code and error.value.result["argument"] == argument
    assert error.value.result["available_fields"] == ["active", "id", "notes", "score"]
    assert json.dumps(request, sort_keys=True) == before
    corrected = request | {argument: _args()[argument]}
    result, _ = worker._result_page(rows, corrected)
    assert result["total"] == 17
    assert [row["id"] for row in result["items"]] == [32, 30]


def test_default_refuses_short_batch_but_explicit_consent_keeps_whole_pages():
    rows = _collection(width=470)
    query = _args(page_count=4)
    denied, page = worker._result_page(rows, query)
    assert denied["code"] == "page_batch_too_large" and denied["offset"] == 0 and page is None
    assert "items" not in denied and denied["retry"] == {"page_index": 0, "page_limit": 2, "page_count": 3}
    result, page = worker._result_page(rows, query | {"allow_fewer_pages": True})
    assert result["page_count_returned"] == 3 and page["next_index"] == result["next_page_index"] == 3
    assert page == {"first_index": 0, "index": 2, "size": 2, "next_index": 3}
    assert [item["id"] for item in result["items"]] == [32, 30, 28, 26, 24, 22]
    next_result, _ = worker._result_page(rows, query | {"page_index": 3, "page_count": 1})
    assert [item["id"] for item in next_result["items"]] == [20, 18]


@pytest.mark.parametrize(("width", "retry_size"), [(500, 5), (700, 2)])
def test_oversize_single_page_uses_exact_aligned_offset_and_keeps_order(width, retry_size):
    rows = _collection(count=50, width=width)
    query = _args(page_index=1, page_limit=10)
    denied, page = worker._result_page(rows, query)
    assert page is None and denied["code"] == "page_too_large" and denied["offset"] == 10
    assert denied["retry"] == {"page_index": 10 // retry_size, "page_limit": retry_size, "page_count": 1}
    if width == 700:
        # Four records fit, but this size would require rounding the original offset.
        wrong, _ = worker._result_page(rows, query | {"page_index": 2, "page_limit": 4})
        assert len(wrong["items"]) == 4 and wrong["items"][0]["id"] == 32
    first, page = worker._result_page(rows, query | denied["retry"])
    following, _ = worker._result_page(rows, query | denied["retry"] | {"page_index": page["next_index"]})
    assert [item["id"] for item in first["items"] + following["items"]] == [28 - 2 * i for i in range(2 * retry_size)]


def test_record_too_large_stops_shrinking_and_allows_an_explicit_projection():
    rows = _collection(width=3500)
    query = _args(page_index=2, page_limit=5)
    denied, page = worker._result_page(rows, query)
    assert page is None and denied["code"] == "record_too_large" and denied["offset"] == 10
    assert "retry" not in denied and "items" not in denied
    result, _ = worker._result_page(rows, query | {"fields": ["id"]})
    assert [item["id"] for item in result["items"]] == [12, 10, 8, 6, 4]


def test_message_arriving_at_readback_invalidates_old_cache_without_leaking_rows(monkeypatch, tmp_path):
    events = tmp_path / "events.jsonl"
    row_source = _collection()["r1"][0]
    commands = [{"name": "notes.list-records", "arguments": {}},
                {"name": "read_result", "arguments": _args(fields=["id"])},
                {"name": "read_result", "arguments": _args(fields=["id"])},
                {"name": "notes.list-records", "arguments": {}},
                {"name": "read_result", "arguments": _args(result_id="r2", fields=["id"])},
                {"name": "notes.read-bulk-text", "arguments": {}}]
    stream = BytesIO(b"".join(json.dumps(command).encode() + b"\n" for command in commands))
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=stream))
    monkeypatch.setattr(worker.subprocess, "check_output", lambda *a, **kw: json.dumps([
        {"command": name, "parameters": [], "oracle_function": name} for name in ("list-records", "read-bulk-text")
    ]))

    def read(argv):
        with events.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"fn": argv[1], "w": False}) + "\n")
        return row_source if argv[1] == "list-records" else "large-body" * 500

    monkeypatch.setattr(worker, "_cli_result", read)
    notifications = iter([[], [{"type": "user_message", "content": "Stop reading the earlier snapshot."}], [], [], [], []])
    channel = SimpleNamespace(events_jsonl_path=events, read_notifications=lambda: next(notifications))
    messages = []
    assert worker._live_agent("Locate records.", channel, SimpleNamespace(is_alive=lambda: True), {"notes"}, messages.append) is False
    first, revoked, expired, fresh, accepted, oversized = messages[1:]
    assert json.loads(first["observation"])["result_id"] == "r1"
    assert revoked["messages"] and not expired["messages"]
    for rejected in (revoked, expired):
        assert set(rejected) == {"observation", "truncated", "messages", "read_verified", "verified_write", "blocked", "page"}
        payload = json.loads(rejected["observation"])
        assert payload["code"] == "snapshot_unavailable" and "items" not in payload
        assert rejected["page"] is None and rejected["read_verified"] is False
    assert json.loads(fresh["observation"])["result_id"] == "r2"
    assert accepted["read_verified"] and json.loads(accepted["observation"])["items"] == [{"id": 32}, {"id": 30}]
    assert oversized["truncated"] and oversized["page"] is None and not oversized["read_verified"]
    assert json.loads(oversized["observation"])["code"] == "result_too_large"
    assert "large-body" not in oversized["observation"]
