"""Unrelated warehouse fixtures for window scope, decision repair and output reservations."""
import json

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
