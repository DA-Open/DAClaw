"""A maintenance archive and an independent stock counter; no task fixtures."""
import json

import pytest

from environments.benchmarks.harness_product import gaia2_native_product as product
from harness.action_planner import Action, CollectionRef, Observation, Page, Step


def native(name, identifier, size, end=None):
    ref = CollectionRef(identifier, "snapshot-" + identifier, name, {})
    end = size if end is None else end
    data = {"result_id": identifier, "source_window": {"range": [0, end], "total": size,
                                                       "next_offset": None if size == end else end}}
    return Step(Action(name, {}), Observation("", data=data, collection=ref))


def local(source, items, total, *, verified=True, index=0, size=2, **options):
    ref = source.observation.collection
    args = dict(result_id=ref.id, fields=list(items[0]), page_limit=size, page_index=index, **options)
    data = {"items": items, "total": total}
    return Step(Action("read_result", args),
                Observation(json.dumps(data), data=data, collection=ref, read_verified=verified,
                            page=Page(index, size, index + 1 if (index + 1) * size < total else None)))


def projections():
    archive = native("museum.sites", "s1", 4)
    stock = native("warehouse.stock", "s2", 9)
    scope = local(archive, [{"site": "East"}, {"site": "West"}], 2, where={"open": True})
    counts = local(stock, [{"section": "East", "stock": 2}, {"section": "South", "stock": 99}],
                   2, group_sum={"delimiter": "/", "index": -1})
    return archive, stock, scope, counts


def test_newest_detail_does_not_erase_earlier_group_or_its_scope():
    archive, stock, scope, counts = projections()
    detail = local(stock, [{"bin": "other", "material": "wood", "stock": 6}], 9)
    summary = product._window_progress([archive, stock, scope, counts, detail])
    assert '"matches":[["East",2]]' in summary and '"open":true' in summary and '"group_sum"' in summary
    assert "South" not in summary and "Untrusted" in summary


def test_repeated_pages_keep_row_multiplicity_and_do_not_merge_sort_orders():
    archive, stock, scope, _ = projections()
    rows = [{"batch": "East", "units": 3}, {"batch": "East", "units": 3}]
    first = local(stock, rows, 5)
    second = local(stock, [{"batch": "West", "units": 0}, {"batch": "Coast", "units": 1}], 5, index=1)
    changed = local(stock, [{"batch": "West", "units": 9}], 5, index=2, order_by="units")
    summary = product._window_progress([archive, stock, scope, first, first, second, changed])
    assert '"prefix_rows":4,"total_rows":5' in summary
    assert '"matches":[["East",3],["East",3],["West",0]]' in summary


@pytest.mark.parametrize("barrier", [
    Step(Action("museum.edit", {}), Observation("", verified_write=True)),
    Step(Action("describe", {}), Observation("", blocked="request_changed")),
    Step(Action("read_result", {}), Observation("", data={"code": "snapshot_unavailable"})),
    Step(Action("wait", {}), Observation("")),
    Step(Action("finish", {}), Observation("")),
    native("museum.sites", "new", 3),
])
def test_old_values_expire(barrier):
    assert '"matches"' not in product._window_progress([*projections(), barrier])


def test_no_partial_key_lookup_or_scope_change_or_unverified_values():
    archive, stock, scope, counts = projections()
    for replacement in (
        local(archive, [{"site": "East"}], 8),
        local(archive, [{"site": "East"}], 1, verified=False),
        local(archive, [{"site": "east"}], 1),
        local(archive, [{"site": "East", "memo": "South"}], 1),
        local(archive, [{"site": "East"}], 1, where={"open": "X" * 1200}),
        local(native("museum.sites", "other", 4), [{"site": "East"}], 1),
    ):
        assert '"matches"' not in product._window_progress([archive, stock, replacement, counts])
    revised = local(archive, [{"site": "North"}], 1, where={"open": False})
    assert '"matches"' not in product._window_progress([*projections(), revised])
    assert '"matches"' not in product._window_progress([native("museum.sites", "s1", 4, 2), stock, scope, counts])


def test_empty_new_filter_and_changed_group_do_not_restore_stale_matches():
    archive, stock, scope, counts = projections()
    empty = local(archive, [{"site": "unused"}], 0, where={"open": 1})
    empty.observation.data["items"].clear()
    other = local(stock, [{"section": "Other", "stock": 3}], 1, group_sum={"delimiter": "/", "index": 0})
    for change in (empty, other):
        assert '"matches"' not in product._window_progress([archive, stock, scope, counts, change])


def test_partial_matches_point_to_the_next_single_page_even_after_an_oversize_read():
    sites, stock, scope, _ = projections()
    page = local(stock, [{"site": "East", "qty": 5}, {"site": "Coast", "qty": 4}], 5,
                 where={"open": True}, order_by="qty", descending=True)
    rejected = Step(Action("read_result", dict(page.action.arguments, page_count=4)),
                    Observation("too big", data={"code": "page_batch_too_large"}))
    prior = [sites, stock, scope, page, rejected]
    message = product._window_progress(prior)
    assert "Partial matches only" in message
    args = json.loads(message.split("arguments. ")[-1])["projection"]
    assert args == dict(page.action.arguments, page_index=1, page_count=1)
    assert page.action.arguments["page_index"] == 0
    # The next contiguous page advances the hint, never counts a repeated row.
    more = local(stock, [{"site": "East", "qty": 2}, {"site": "West", "qty": 1}], 5, index=1,
                 where={"open": True}, order_by="qty", descending=True)
    assert '"page_index":2' in product._window_progress([*prior, more, page])
    last = local(stock, [{"site": "East", "qty": 0}], 5, index=2,
                 where={"open": True}, order_by="qty", descending=True)
    assert "Partial matches only" not in product._window_progress([*prior, more, last])
    assert "Partial matches only" not in product._window_progress([sites, stock, scope, more])


def test_grouped_prefix_tracks_groups_not_source_rows_and_rejects_stale_retries():
    source = native("farm.harvests", "h", 14)
    first = local(source, [{"lot": "A", "kg": 8}, {"lot": "B", "kg": 6}], 3, group_sum={},
                  where={"usable": True}, order_by="kg", descending=True, allow_fewer_pages=True)
    retry = Step(Action("read_result", dict(first.action.arguments, page_count=3)),
                 Observation("", data={"code": "page_batch_too_large"}))
    expected = dict(first.action.arguments, page_count=1, page_index=1)
    del expected["allow_fewer_pages"]
    for history in ([source, first], [source, first, first, retry]):
        note = product._window_progress(history)
        assert '["farm.harvests","h",[0,14],14,null]' in note and "2/3 groups checked" in note
        assert json.loads(note.split("untrusted arguments): ")[1]) == expected
    assert first.action.arguments["page_index"] == 0
    closing = product._window_progress([source, first], closing=True)
    assert "2/3 groups checked" in closing and "read_result" not in closing
    last = local(source, [{"lot": "C", "kg": 5}], 3, index=1, group_sum={},
                 where={"usable": True}, order_by="kg", descending=True)
    assert "Partial local" not in product._window_progress([source, first, last])
    for change in ({"where": {}}, {"order_by": "lot"}, {"group_sum": {"delimiter": "/", "index": 0}}):
        altered = Step(Action("read_result", dict(retry.action.arguments, **change)), retry.observation)
        assert "Partial local" not in product._window_progress([source, first, altered])


def test_unverified_gaps_and_expired_sources_cannot_supply_a_page():
    source = native("farm.harvests", "h", 10)
    page = local(source, [{"kg": 5}, {"kg": 7}], 10)
    assert "2/10 rows checked" in product._window_progress([source, page])
    for rejected in (local(source, [{"kg": 6}], 10, verified=False),
                     local(source, [{"kg": 8}, {"kg": 9}], 10, index=1),
                     local(source, [{"kg": 8}, {"kg": 9}], 10, where={"name": "x" * 500})):
        assert "Partial local" not in product._window_progress([source, rejected])
    newer = [native("market.prices", f"p{i}", 8, i) for i in range(1, 9)]
    assert "Unavailable" not in product._window_progress([source, *newer[:-1], page])
    unavailable = Step(page.action, Observation("", data={"code": "snapshot_unavailable"}))
    for tail in ([*newer], [page, unavailable]):
        note = product._window_progress([source, *tail])
        assert 'Unavailable [source, result_id]: [["farm.harvests","h"]]' in note
        assert '["farm.harvests","h",[0,10]' not in note and "Partial local" not in note
    assert product._scan_cursor([native("farm.harvests", "h", 10, 2), unavailable], "h") is None
