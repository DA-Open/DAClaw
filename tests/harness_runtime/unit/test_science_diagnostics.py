"""Independent numerical checks for the optional bounded summaries."""
import hashlib

import pytest

from harness.tools.connectors import data, science


def calculate(columns, rows, **spec):
    pytest.importorskip("pandas")
    pytest.importorskip("scipy")
    source = data.ReadonlyResult(columns, rows, len(rows), False, data._to_csv(columns, rows))
    result, audit = science.compute(spec, source)
    assert audit["spec"] == spec
    assert audit["output_sha256"] == hashlib.sha256(result.csv.encode()).hexdigest()
    return [dict(zip(result.columns, row, strict=True)) for row in result.rows]


@pytest.mark.parametrize("within", [False, True])
def test_ols_diagnostics_match_explicit_refits(within):
    np = pytest.importorskip("numpy")
    site = np.arange(18) % 3
    x = np.arange(18) + site * 4
    z = (x * 3 + np.arange(18) % 5) / 100
    y = x - z * 2 + site + np.arange(18) % 4
    rows = list(zip(site.tolist(), (np.arange(18) % 4).tolist(), x.tolist(), z.tolist(), y.tolist()))
    columns = ["site", "cluster", "x", "z", "y"]
    spec = dict(method="ols", target="y", features=["x", "z"])
    if within:
        spec.update(within="site", cluster="cluster")
    plain = calculate(columns, rows, **spec)
    stats = calculate(columns, rows, diagnostics=True, **spec)

    # Refit with explicit site indicators and omit each observation in turn.
    controls = np.eye(3)[site] if within else np.ones((len(y), 1))
    design = np.column_stack((controls, x, z))
    beta = np.linalg.lstsq(design, y, rcond=None)[0]
    changes = []
    for i in range(len(x)):
        other = np.arange(len(x)) != i
        changes.append(abs(np.linalg.lstsq(design[other], y[other], rcond=None)[0] - beta))
    residual = y - design @ beta
    q, _ = np.linalg.qr(design)
    for before, row in zip(plain, stats, strict=True):
        assert before.items() <= row.items()
        assert row["rmse"] == pytest.approx(np.mean(residual**2)**.5)
        assert row["residual_mae"] == pytest.approx(np.mean(abs(residual)))
        assert row["max_leverage"] == pytest.approx(np.diag(q @ q.T).max())
    if not within:
        assert stats[0]["vif"] is None
    for j, row in zip((-2, -1), stats[-2:], strict=True):
        feature = design[:, j]
        baseline = feature - controls @ np.linalg.lstsq(controls, feature, rcond=None)[0]
        others = np.delete(design, j, axis=1)
        unique = feature - others @ np.linalg.lstsq(others, feature, rcond=None)[0]
        assert row["vif"] == pytest.approx((baseline @ baseline) / (unique @ unique))
        assert row["max_abs_coef_change"] == pytest.approx(np.max(changes, axis=0)[j])


def test_loss_of_rank_under_deletion_is_never_reported_as_robust():
    rows = [(0, i % 3) for i in range(8)] + [(1, 4)]
    result = calculate(["x", "y"], rows, method="ols", target="y", features=["x"], diagnostics=True)
    assert result[1]["max_leverage"] == pytest.approx(1)
    assert all(row["max_abs_coef_change"] is None for row in result)


def test_distribution_by_group_keeps_sparse_counts_and_untrimmed_mean():
    rows = [("A", i, 3) for i in (*range(1, 10), 100)] + [("B", 888888, 9)]
    spec = dict(method="distribution", features=["y", "z"], group="arm", significant_digits=10)
    stats = calculate(["arm", "y", "z"], rows, **spec)
    assert len(stats) == 4 and len({r["period"] for r in stats}) == 4
    assert stats == calculate(["arm", "y", "z"], rows[::-1], **spec)
    sample = {(r["group"], r["feature"]): r for r in stats}
    first = sample["A", "y"]
    assert first["period"] == "sample_1" and first["n"] == 10
    assert [first[k] for k in ("mean", "p05", "q1", "median", "q3", "p95", "iqr", "outlier_n",
                               "trimmed_mean_10pct")] == pytest.approx([14.5, 1.45, 3.25, 5.5, 7.75, 59.05, 4.5, 1, 5.5])
    # Student t(.975,9) from a reference table, and sample variance from raw sums.
    margin = 2.262157163 * ((10285 - 10 * 14.5**2) / 90)**.5
    assert first["mean_lower95"] == pytest.approx(14.5 - margin)
    assert first["mean_upper95"] == pytest.approx(14.5 + margin)
    assert sample["A", "z"]["sample_std"] == 0 and sample["A", "z"]["mean_lower95"] is None
    singleton = sample["B", "y"]
    assert singleton["n"] == 1
    assert all(v is None for k, v in singleton.items() if k not in {"period", "feature", "group", "n"})
    overall, = calculate(["arm", "y", "z"], rows, method="distribution", features=["y"])
    assert overall["period"] == "y" and overall["n"] == len(rows) and "group" not in overall


def test_group_diagnostics_use_pair_specific_ranks_and_welch_intervals():
    stats = pytest.importorskip("scipy.stats")
    a, b, c = [1, 2, 2, 5, 8], [0, 1, 2, 3, 3, 3, 4], [2, 3, 3, 3, 6]
    samples = [(label, value) for label, group in zip("ABC", (a, b, c)) for value in group]
    spec = dict(method="group_test", features=["site"], target="y", significant_digits=10)
    plain = calculate(["site", "y"], samples, **spec)
    detailed = calculate(["site", "y"], samples, diagnostics=True, **spec)
    assert all(before.items() <= row.items() for before, row in zip(plain, detailed, strict=True))
    pair = detailed[0]
    assert (pair["a"], pair["b"]) == ("A", "B")
    delta = sum((i > j) - (i < j) for i in a for j in b) / (len(a) * len(b))
    assert pair["cliffs_delta"] == pytest.approx(delta)
    assert pair["mean_diff"] == pytest.approx(sum(a) / len(a) - sum(b) / len(b))
    interval = stats.ttest_ind(a, b, equal_var=False).confidence_interval()
    assert [pair["welch_lower95"], pair["welch_upper95"]] == pytest.approx(interval)
    tied, = calculate(["site", "y"], [("a", 2), ("b", 7)] * 5, diagnostics=True, **spec)
    assert tied["cliffs_delta"] == -1 and tied["mean_diff"] == -5
    assert tied["welch_lower95"] is tied["welch_upper95"] is None


def test_distribution_bounds_and_incompatible_options():
    spec = dict(method="distribution", features=["y"], group="site")
    with pytest.raises(ValueError, match="10 groups"):
        calculate(["site", "y"], [(i, i * 2) for i in range(11)], **spec)
    with pytest.raises(ValueError, match="column missing.*group"):
        calculate(["y"], [(1,), (2,)], **spec)
    with pytest.raises(ValueError, match="finite"):
        calculate(["site", "y"], [("a", None), ("a", 2)], **spec)
    model = dict(method="linear_regression", features=["x"], target="y", key="id", test_size=.2)
    for invalid in (model | {"diagnostics": True}, model | {"group": "arm"}, spec | {"group": "y"},
                    spec | {"target": "z"}, spec | {"diagnostics": True},
                    dict(method="ols", target="y", features=["x"], diagnostics=1)):
        with pytest.raises(ValueError):
            science.validate_science(invalid)


def test_stratified_reversal_and_incomplete_coverage():
    # Most exposed observations come from the low-baseline stratum.
    rows = [("low", 1, 4)] * 6 + [("low", 0, 2)] * 2
    rows += [("high", 1, 15)] * 2 + [("high", 0, 11)] * 4
    rows += [("other", 0, 7), ("low", None, 90)]
    spec = dict(method="stratified", features=["x"], key="id", group="band", target="y")
    data_rows = [(i, *r) for i, r in enumerate(rows)]
    result, = calculate(["id", "band", "x", "y"], data_rows, **spec)
    assert (result["eligible"], result["unknown"], result["exposed"], result["control"]) == (16, 1, 8, 7)
    assert result["overlap_n"] == 14 and result["overlap_strata"] == 2
    assert result["raw_gap"] == pytest.approx(54 / 8 - 55 / 7)
    assert result["overlap_gap"] == pytest.approx(54 / 8 - 48 / 6)
    assert result["adjusted_gap"] == pytest.approx((8 * 2 + 6 * 4) / 14)
    assert result["lower95"] is result["upper95"] is None
    assert calculate(["id", "band", "x", "y"], data_rows[::-1], **spec) == [result]
    pilot, = calculate(["id", "band", "x", "y"], data_rows, uptake=.25, **spec)
    assert pilot["scenario_switches"] == 1.5
    assert pilot["scenario_total_gap"] == .25 * (2 * 2 + 4 * 4)
    with pytest.raises(ValueError, match="uptake"):
        calculate(["id", "band", "x", "y"], data_rows, uptake=25, **spec)


def test_stratified_interval_and_no_overlap():
    from math import sqrt
    t = pytest.importorskip("scipy.stats").t
    rows = [(i, i // 4, i % 4 // 2, i // 4, i % 4) for i in range(8)]
    adjusted, unsupported = calculate(["id", "band", "x", "z", "y"], rows, method="stratified",
                                      features=["x", "z"], key="id", group="band", target="y")
    assert adjusted["adjusted_gap"] == 2
    margin = t.ppf(.975, 4) * sqrt(.25)
    assert adjusted["lower95"] == pytest.approx(2 - margin)
    assert adjusted["upper95"] == pytest.approx(2 + margin)
    assert unsupported["overlap_n"] == 0 and unsupported["adjusted_gap"] is None


@pytest.mark.parametrize("rows", [
    [(1, "A", 1, 2), (1, "A", 0, 7)], [(1, None, 1, 2), (2, "A", 0, 7)],
    [(1, "A", 2, 2), (2, "A", 0, 7)], [(1, "A", 1, None), (2, "A", 0, 7)],
])
def test_stratified_rejects_bad_unit_or_measure(rows):
    with pytest.raises(ValueError):
        calculate(["id", "band", "x", "y"], rows, method="stratified", features=["x"],
                  key="id", group="band", target="y")


def test_stratified_decision_diagnostics_use_full_precision_and_disjoint_arms():
    # Three exposures in one common population with 1, 2 and 3 treated units.
    rows = [(i, "all", int(i < 1), int(i < 2), int(i < 3), float(i*i)) for i in range(5)]
    spec = dict(method="stratified", features=["a", "b", "c"], key="key", group="band", target="score",
                diagnostics=True, uptake=.25, significant_digits=4)
    cols = ["key", "band", "a", "b", "c", "score"]
    a, b, c = calculate(cols, rows, **spec)
    assert a["supported_controls"] == 4 and a["scenario_switches"] == 1
    assert a["scenario_adverse_gap"] == a["scenario_total_gap"] == -7.5
    assert a["reach_gap_n"] == 3 and a["reach_gap_r"] == pytest.approx(-1)
    assert a["lower95"] is None
    rows[-1] = (4, "all", 0, 0, None, 16.)
    mixed = calculate(cols, rows, **spec)
    assert mixed[2]["unknown"] == 1
    assert all(x["reach_gap_r"] is None for x in mixed)


def test_stratified_pilot_keeps_adverse_strata_separate_and_no_overlap_blank():
    rows = [(1, "A", 1, 0, 5), (2, "A", 0, 0, 1), (3, "B", 1, 1, 2), (4, "B", 0, 1, 4)]
    a, b = calculate(["id", "band", "a", "b", "y"], rows, method="stratified", features=["a", "b"],
                     key="id", group="band", target="y", diagnostics=True, uptake=.5)
    assert a["scenario_total_gap"] == 1 and a["scenario_adverse_gap"] == -1
    assert b["supported_controls"] == 0 and b["scenario_total_gap"] is None and b["scenario_adverse_gap"] is None
    assert a["reach_gap_r"] is None


def paired(rows, **options):
    spec = dict(method="paired_window", key="unit", day="day", group="event", window_days=2, features=["y"])
    return calculate(["unit", "day", "event", "y"], rows, **(spec | options))


def test_paired_window_has_exclusive_event_day_and_disjoint_exclusions():
    def series(key, values, events):
        return [(key, f"2024-03-{i:02}", events.get(i), v) for i, v in enumerate(values, 1)]

    rows = (series("a", [1, 1, 999, 3, 5], {3: "start"})
            + series("b", [3, 3, None, 1, 3], {3: "start"})
            + series("c", [1, 2, 3, 4], {3: "start"})
            + series("d", [1, 2, 3, 4], {2: "start", 3: "start"})
            + series("e", [1, 2, 3], {2: "start", 3: "stop"})
            + series("f", [1, 2, 3], {2: "mixed"})
            + series("g", [1, 2, 3], {})
            + series("h", [1, None, 1, 1, 2], {3: "start"})
            + series("i", [1, 2, 3], {2: "stop"}))
    start, stop = paired(rows)
    assert start["direction"] == "start" and start["paired_n"] == 2
    assert (start["mean_before"], start["mean_after"], start["mean_change"]) == (4, 6, 2)
    assert start["lower95"] < 0 < start["upper95"]
    assert [start[k] for k in ("subjects", "no_event", "mixed", "repeated")] == [9, 1, 2, 1]
    assert start["incomplete"] == 2 and stop["incomplete"] == 1
    assert stop["paired_n"] == 0 and stop["mean_change"] is stop["lower95"] is None
    assert paired(rows[::-1]) == [start, stop]
    with pytest.raises(ValueError, match="duplicate"):
        paired(rows + rows[:1])
    with pytest.raises(ValueError, match="date"):
        paired(rows + [("late", "2024-02-30", None, 2)])
    with pytest.raises(ValueError):
        paired(rows, window_days=0)
    with pytest.raises(ValueError):
        paired(rows, day="event")


def test_paired_window_no_usable_event_still_counts_exclusions():
    row, = paired([("a", "2024-01-01", "mixed", 1), ("b", "2024-01-02", None, 1)])
    assert row["mixed"] == row["no_event"] == 1 and row["paired_n"] == 0
    assert row["mean_change"] is None


def cohort(rows, **options):
    spec = dict(method="stratified", key="person", group="band", target="score", features=["last_use"],
                diagnostics=True, uptake=.25, window=dict(start="2024-02-28", end="2024-03-02",
                active_on="last_active", observed="tracked", candidate="item"))
    return calculate(["person", "band", "score", "last_active", "tracked", "item", "last_use"],
                     rows, **(spec | options))


def test_windowed_stratification_preserves_population_and_unknowns():
    rows = [(i, "A", i*i, "2024-03-01", 1, label, "2024-02-28" if i < k else "2024-02-27")
            for i in range(5) for k, label in enumerate("xyz", 1)]
    rows += [(6, "A", 1000, "2024-02-29", 0, None, None),
             (7, "A", 2000, "2024-02-27", 1, None, None),
             (8, "A", 3000, None, None, None, None)]
    a, b, c = cohort(rows)
    assert [a["exposed"], b["exposed"], c["exposed"]] == [1, 2, 3]
    assert (a["active_n"], a["unobserved_n"], a["outside_n"], a["unknown_activity_n"]) == (6, 1, 1, 1)
    assert a["eligible"] == 5 and a["control"] == 4 and a["reach_gap_r"] == pytest.approx(-1)
    assert a["adjusted_gap"] == -7.5 and a["scenario_switches"] == 1
    assert cohort(rows[::-1]) == [a, b, c]
    for extra in (rows[0], (1, "B", 1, "2024-03-01", 1, "w", "2024-03-01"),
                  (9, "B", 3, "2024-03-02", 1, "w", None),
                  (9, "B", 3, "2024-02-29", 1, "w", "2024-03-02"),
                  (9, "B", 3, "2024-02-29", 1, "w", None),
                  (9, "B", 3, "2024-02-29", 1, None, "2024-02-27"),
                  (9, "B", 3, "2024-02-29", 0, "w", "2024-02-28")):
        with pytest.raises(ValueError):
            cohort(rows + [extra])


def test_windowed_cohort_never_turns_untracked_people_into_controls():
    rows = [(1, "A", 90, "2024-02-29", None, None, None),
            (2, "A", 10, "2024-02-29", 1, "x", "2024-02-29"),
            (3, "A", 99, "2024-02-29", 1, None, None)]
    record, = cohort(rows)
    assert record["eligible"] == 2 and record["unobserved_n"] == record["control"] == 1
    assert record["adjusted_gap"] == -89 and record["lower95"] is None
    with pytest.raises(ValueError):
        cohort(rows, window=dict(active_on="last_active", observed="tracked", candidate="item",
                                 start="2024-03-01", end="2024-03-01"))


def test_calendar_days_and_proxy_conflicts_are_explicit():
    rows = [("p", f"2024-02-{i}", "move" if i == 28 else None, i) for i in (26, 27, 28, 29)]
    rows.append(("p", "2024-03-01", None, 30))
    row, = paired(rows)
    assert row["mean_change"] == 6 and row["lower95"] is None
    with pytest.raises(ValueError, match="date"):
        paired([*rows, ("a", "2024-01-01 01:00:00", None, 1)])
    result, = cohort([(1, "A", 4, "2024-02-28", 1, "score", "2024-03-01"),
                      (2, "A", 6, "2024-02-29", 1, None, None)])
    assert result["period"] == "score" and result["chronology_conflicts"] == 1
    assert result["window_start"] == "2024-02-28" and result["window_end_exclusive"] == "2024-03-02"
    assert result["adjusted_gap"] == -2
    with pytest.raises(ValueError, match="no observed"):
        cohort([(1, "A", 4, "2024-02-28", 0, "item", None),
                (2, "A", 6, "2024-02-29", 0, None, None)])


def test_isolation_is_opt_in_chronological_and_blind_to_missing_outcomes():
    def history(events):
        return [("p", f"2024-01-{i:02}", events.get(i), i * i) for i in range(1, 21)]
    data = history({3: "start", 7: "stop", 12: "start", 18: "stop"})
    assert paired(data)[0]["mixed"] == 1
    first, = paired(data[::-1], event_policy="first_isolated")
    assert first["direction"] == "start" and first["selected_from_repeats"] == 1
    assert first["mean_change"] == 144 and first["event_days"] == 4
    # Removing a measurement cannot promote the later, more complete event.
    del data[9]
    missing, = paired(data, event_policy="first_isolated")
    assert missing["incomplete"] == 1 and missing["mean_change"] is None
    close, = paired(history({3: "start", 7: "start"}), event_policy="first_isolated")
    assert close["repeated"] == 1 and close["paired_n"] == 0
