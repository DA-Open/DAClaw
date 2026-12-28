"""Unrelated warehouse fixtures for window scope, decision repair and output reservations."""
from io import BytesIO
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import gaia2_native_worker as worker
from environments.benchmarks.harness_product import gaia2_native_product as product


def test_projected_views_keep_source_extent_and_filter_across_adjacently_observed_rows():
    views, windows = {}, {}
    for start in (0, 2, 4):
        items = {str(i): {"region": "A" if i%3 == 0 else "B"} for i in range(start,start+2)}
        page = {"data":{"orders":items,"range":[start,start+2],"total":7}}
        args = {"offset":start,"limit":2,"warehouse":"X"}
        rows = worker._source_window("inventory.list-orders",args,page)
        view = f"r{start}"
        records, windows[view] = worker._combine_windows(rows,"inventory.list-orders",args,windows,views)
        views[view] = records, {"region"}
    assert windows["r4"][1] == {"range":[0,6],"total":7,"next_offset":6,"combined":True}
    assert len(views["r0"][0]) == 2
    req = {"result_id":"r4","page_index":0,"page_limit":5,"fields":["region"],"where":{"region":"A"}}
    assert worker._result_page(views,req)[0]["total"] == 2
    next_page = ([{"region":"A"}], {"range":[6,7],"total":7,"next_offset":None})
    for args, total in (({"warehouse":"Y"},7), ({"warehouse":"X"},8)):
        different = next_page[0], dict(next_page[1], total=total)
        assert len(worker._combine_windows(different,"inventory.list-orders",args,windows,views)[0]) == 1
    partial = {"orders":[{"region":"A"}],"orders_range":[7,8],"total_orders":11,"total_returned_orders":1}
    assert worker._source_window("inventory.list-orders",{"offset":7},partial)[1]["next_offset"] == 8
    assert worker._source_window("inventory.list-orders",{"offset":8},partial) is None
    assert worker._source_window("inventory.list-orders",{},{"data":{"orders":{"z":{}},"range":[0,1],"total":1}}) is None


def test_exact_echo_requires_a_local_or_verified_read_and_never_submits_or_writes():
    obj = lambda name: json.dumps({"name":name,"arguments":{}})
    repeated = lambda name: obj(name) + "\n\n[thinking] fixture. " + obj(name)
    assert product._worker_action(repeated("describe"),[])[1] is True
    reads = [product.Step(product.Action("warehouse.list",{}),product.Observation("ok",read_verified=True))]
    assert product._worker_action(repeated("warehouse.list"),reads)[1]
    for text in [repeated("finish"),repeated("warehouse.create"),obj("describe")+obj("read_result"),
                 obj("read_result")*3,repeated("warehouse.unknown")]:
        with pytest.raises(ValueError):
            product._worker_action(text,reads)


def test_gap_filling_both_directions_does_not_treat_an_end_as_complete():
    views, windows = {}, {}
    for start in (0, 4, 2):
        items=[{"part":i} for i in range(start,start+2)]
        begin={"range":[start,start+2],"total":6,"next_offset":start+2}
        key="r"+str(start)
        rows, windows[key]=worker._combine_windows((items,begin),"stock.list",{},windows,views)
        views[key]=rows, {"part"}
    assert windows["r4"][1]["next_offset"]==2
    assert windows["r2"][1]["range"]==[0,6] and windows["r2"][1]["next_offset"] is None
    assert [r["part"] for r in rows]==list(range(6))


def test_grouped_result_warns_only_for_mixed_widths_after_filtering():
    rows = [
        {"lot": "p:E:bin1", "qty": 2, "live": True},
        {"lot": "p:shelf:E:bin2", "qty": 5, "live": True},
        {"lot": "W:bin3", "qty": 99, "live": False},
    ]
    source = {"r1": (rows, set(rows[0]))}
    args = dict(result_id="r1", fields=["lot", "qty"], group_sum={"delimiter": ":", "index": -2},
                page_index=0, page_limit=10, where={"live": True})
    result, _ = worker._result_page(source, args)
    assert result["items"] == [{"lot": "E", "qty": 7}]
    assert result["rows_by_part_count"] == {"3": 1, "4": 1}
    assert "rows_by_part_count" not in worker._result_page(source, dict(args, group_sum={}))[0]
    rows[1]["lot"] = "p:E:bin2"
    assert "rows_by_part_count" not in worker._result_page(source, args)[0]


def test_warehouse_group_by_is_bounded_to_requested_filtered_projection():
    rows=[dict(zone=z, kg=w, in_stock=ok) for z,w,ok in [
        ("store-a|north|X",3,True),("store-b|south|Y",6,True),("store-c| north |Z",4,True),
        ("store-d|south|Z",5,False)]]
    args=dict(result_id="r1",fields=["zone","kg"],group_sum={"delimiter":"|","index":-2},
              page_index=0,page_limit=10,where={"in_stock":True},order_by="kg",descending=True)
    source={"r1":(rows,set(rows[0]))}
    assert worker._result_page(source,args)[0]["items"]==[{"zone":"north","kg":7},{"zone":"south","kg":6}]
    with pytest.raises(worker._ResultReadError):
        worker._result_page(source,dict(args,group_sum={"delimiter":"|","index":9}))
    rows[0]["kg"]=None
    with pytest.raises(worker._ResultReadError):
        worker._result_page(source,args)


def test_conflicting_short_refresh_invalidates_older_prefix_for_future_pages():
    windows, views = {}, {}

    def fetch(start, values):
        key = f"r{len(views)}"
        window = ([{"v": value} for value in values],
                  {"range": [start, start + len(values)], "total": 4})
        rows, windows[key] = worker._combine_windows(
            window, "stock.list", {"offset": start, "limit": len(values)}, windows, views)
        views[key] = rows, {"v"}
        return [r["v"] for r in rows], windows[key][1]["range"]

    fetch(0, [1, 2])
    fetch(0, [9])
    # The latest refresh contradicts the old prefix. Row 1 must be fetched again.
    assert fetch(2, [3, 4]) == ([3, 4], [2, 4])
    assert fetch(1, [8]) == ([9, 8, 3, 4], [0, 4])
    assert views["r0"][0][0]["v"] == 1


def test_group_sum_preserves_exact_integer_order_and_rejects_numeric_overflow():
    rows = [{"lot": "A", "qty": 2**53}, {"lot": "B", "qty": 2**53}, {"lot": "B", "qty": 1}]
    source = {"r1": (rows, {"lot", "qty"})}
    args = dict(result_id="r1", fields=["lot", "qty"], group_sum={}, order_by="qty",
                descending=True, page_index=0, page_limit=2)
    result, _ = worker._result_page(source, args)
    assert result["items"][0] == {"lot": "B", "qty": 2**53 + 1}
    rows.extend([{"lot": "B", "qty": 10**400}, {"lot": "B", "qty": 0.5}])
    with pytest.raises(worker._ResultReadError):
        worker._result_page(source, args)


def test_deep_invalid_action_uses_normal_format_recovery():
    with pytest.raises(ValueError):
        product._worker_action("[" * 3000 + "]" * 3000, [])


@pytest.mark.parametrize("barrier", [None, "wait", "finish"])
def test_worker_combines_only_uninterrupted_native_reads(monkeypatch, barrier):
    requests = [{"name": "stock.list", "arguments": {"offset": 0}, "scan_windows": True}]
    if barrier:
        requests.append({"name": barrier, "arguments": {"answer": "Update"} if barrier == "finish" else {}})
    requests.extend([
        {"name": "stock.list", "arguments": {"offset": 1}, "scan_windows": True},
        {"name": "read_result", "arguments": {"result_id": "r2", "fields": ["lot", "qty"],
                                              "group_sum": {}, "page_index": 0, "page_limit": 1}},
    ])
    wire = BytesIO(b"".join(json.dumps(item).encode() + b"\n" for item in requests))
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=wire))
    schema = [{"command": "list", "oracle_function": "stock_list",
               "parameters": [{"name": "offset", "type": "integer", "required": True}]}]
    monkeypatch.setattr(worker.subprocess, "check_output", lambda *a, **kw: json.dumps(schema))
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)
    events, observed = [], []
    monkeypatch.setattr(worker, "_jsonl", lambda _: list(events))

    def execute(argv):
        i = len(events)
        assert argv == ["stock", "list", f"--offset={i}"]
        events.append({"fn": "stock_list", "w": False})
        return {"data": {"rows": [{"lot": "A", "qty": i + 1}], "range": [i, i + 1], "total": 2}}

    monkeypatch.setattr(worker, "_cli_result", execute)
    channel = SimpleNamespace(events_jsonl_path="fixture", read_notifications=lambda: [], send_response=lambda _: None)
    thread = SimpleNamespace(is_alive=lambda: True, join=lambda timeout: None)
    worker._live_agent("Inventory", channel, thread, {"stock"}, observed.append)
    assert len(events) == 2 and observed[-1]["read_verified"]
    assert json.loads(observed[-2]["observation"])["source_window"]["range"] == [int(bool(barrier)), 2]
    assert json.loads(observed[-1]["observation"])["items"] == [{"lot": "A", "qty": 2 if barrier else 3}]


def test_mixed_width_group_requires_alignment_before_crediting_totals():
    rows = [{"lot": "line1|North|bin", "qty": 7},
            {"lot": "line2|shelf|North|bin", "qty": 5},
            {"lot": "line3|South|bin", "qty": 10}]
    source = {"r1": (rows, {"lot", "qty"})}
    args = dict(result_id="r1", fields=["lot", "qty"], group_sum={"delimiter": "|", "index": 1},
                order_by="qty", descending=True, page_limit=1, page_index=0)
    with pytest.raises(worker._ResultReadError) as error:
        worker._result_page(source, args)
    issue = error.value.result
    assert issue["code"] == "ambiguous_group_index" and "items" not in issue
    assert issue["suffix_index"] == -2
    assert issue["rows_by_part_count"] == {"3": 2, "4": 1}
    retry = dict(args, group_sum={"delimiter": "|", "index": issue["suffix_index"]})
    first, page = worker._result_page(source, retry)
    last, _ = worker._result_page(source, dict(retry, page_index=page["next_index"]))
    assert first["items"] + last["items"] == [{"lot": "North", "qty": 12}, {"lot": "South", "qty": 10}]
    assert first["total"] == 2 and first["rows_summed"] == 3
    # Deliberately grouping by the second segment must still work when confirmed.
    fixed, _ = worker._result_page(source, dict(args, group_sum=dict(args["group_sum"], from_start=True)))
    assert fixed["total"] == 3 and fixed["items"] == [{"lot": "South", "qty": 10}]
    assert args["group_sum"] == {"delimiter": "|", "index": 1}


def test_group_alignment_uses_only_filtered_rows_and_rejects_bad_confirmation():
    rows = [{"lot": "L:A:1", "qty": 7, "live": True}, {"lot": "L:B:A:2", "qty": 5, "live": False}]
    args = dict(result_id="r1", fields=["lot", "qty"], group_sum={"delimiter": ":", "index": 1},
                page_limit=10, page_index=0)
    source = {"r1": (rows, set(rows[0]))}
    result, _ = worker._result_page(source, dict(args, where={"live": True}))
    assert result["items"] == [{"lot": "A", "qty": 7}]
    for option in ({"delimiter": ":", "index": -2, "from_start": True},
                   {"delimiter": ":", "index": 1, "from_start": 1},
                   {"delimiter": ":", "index": 1, "from_start": False}):
        with pytest.raises(worker._ResultReadError):
            worker._result_page(source, dict(args, group_sum=option))


def test_group_sum_checks_decimal_totals_independently_across_pages():
    from decimal import Decimal

    rows = [{"site": f"unit-{i}:rack:W:bin" if i % 2 else f"unit-{i}:W:bin", "cost": x}
            for i, x in enumerate([0.1, 0.2, 5, -5])]
    rows += [{"site": "unit-4:E:bin", "cost": 0.3}]
    args = dict(result_id="r", fields=["site", "cost"], group_sum={"delimiter": ":", "index": -2},
                page_limit=1, order_by="site")
    expected = {}
    for row in rows:
        key = row["site"].rsplit(":", 2)[1]
        expected[key] = expected.get(key, Decimal(0)) + Decimal(str(row["cost"]))
    found = {}
    for i in range(len(expected)):
        result, _ = worker._result_page({"r": (rows, set(rows[0]))}, dict(args, page_index=i))
        item, = result["items"]
        found[item["site"]] = Decimal(str(item["cost"]))
    assert found == expected
