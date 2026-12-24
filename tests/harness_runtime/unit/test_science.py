"""Check the numerical stage independently of model prompts and grading."""
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness.personal.baseline import BaselineWriter
from harness.results.checkers.analysis_evidence import AnalysisEvidence, AnalysisEvidenceError
from harness.tools import PolicyToolCatalog
from harness.tools.connectors import data, data_sql, science
from harness.tools.connectors.data import FullCsvLimit, ReadonlyResult, file_digest
from .test_data_connector import call, session

MODEL = dict(method="gaussian_nb", features=["x"], key="id", target="y", split="part",
             probability_for="wanted", output="p")
ROWS = [
    (6, "predict", 1, None, "b", 0.5),
    (1, "train", 0, "a", None, 0),
    (2, "train", 2, "a", None, 0),
    (3, "train", 2, "b", None, 0),
    (4, "train", 4, "b", None, 0),
    (5, "predict", 2, None, "a", 0.1),
]


def table(rows=ROWS):
    columns = ["id", "part", "x", "y", "wanted", "extra"]
    return ReadonlyResult(columns, rows, len(rows), False, data._to_csv(columns, rows))


@pytest.mark.parametrize("change", [
    {"method": "eval"}, {"code": "print(1)"}, {"path": "x"}, {"features": ["y"]},
    {"score_all": True}, {"weights": [.5, .5], "components": ["y"]},
    {"weights": [.5, .3, .2], "components": ["extra", "extra"]},
    {"features": ["x", "x"]}, {"test_size": .2}, {"seed": True},
    {"weights": [0.3, 0.8], "components": ["extra"]}, {"var_smoothing": float("nan")},
])
def test_only_bounded_recipes(change):
    with pytest.raises(ValueError):
        science.validate_science(MODEL | change)


def test_science_errors_identify_projection_and_class_column_contract():
    with pytest.raises(ValueError, match="probability_for.*SQL column name"):
        science.validate_science(MODEL | {"probability_for": 1})
    with pytest.raises(ValueError, match="probability_for.*absent.*alias as a string"):
        science.compute(MODEL | {"probability_for": "absent"}, table())
    with pytest.raises(ValueError, match="features.*missing_feature"):
        science.compute(MODEL | {"features": ["missing_feature"]}, table())


@pytest.mark.parametrize("sql_type", ["BIGINT", "DECIMAL(20,0)", "VARCHAR"])
def test_exact_inputs_do_not_collapse_to_constant_values(sql_type):
    import duckdb

    pytest.importorskip("pandas")
    with duckdb.connect() as con:
        sql = f"SELECT CAST(x AS {sql_type}) AS x FROM (VALUES (9007199254740992), (9007199254740993)) t(x)"
        source = data.run_readonly(con, sql, full_csv=True, science=True)
    with pytest.raises(ValueError, match="precision"):
        science.compute({"method": "describe", "features": ["x"]}, source)


def test_gaussian_posterior_and_row_alignment():
    pytest.importorskip("sklearn")
    spec = MODEL | {"weights": [0.75, 0.25], "components": ["extra"]}
    result, audit = science.compute(spec, table())
    # Equal class priors, means 1 and 3, unit variance. At x=1 posterior for b is 1/(1+exp(2)).
    assert result.rows[0] == pytest.approx((6, .75 * .119202922 + .25 * .5))
    assert result.rows[1] == pytest.approx((5, .75 * .5 + .25 * .1))
    assert audit["train_rows"] == 4 and audit["scored_rows"] == 2
    assert hashlib.sha256(result.csv.encode()).hexdigest() == audit["output_sha256"]
    changed = [(*row[:3], "different", *row[4:]) if row[1] == "predict" else row for row in ROWS]
    assert science.compute(spec, table(changed))[0].csv == result.csv


def test_holdout_calibration_reproducible():
    pytest.importorskip("sklearn")
    rows = [(i, "", i, "a" if i < 12 else "b", "a", 0) for i in range(24)]
    spec = MODEL | {"score_all": True, "test_size": .25, "seed": 8, "calibrate_sigmoid": True}
    del spec["split"]
    result, audit = science.compute(spec, table(rows))
    assert audit["train_rows"] == 18 and audit["includes_training"]
    assert [r[0] for r in result.rows] == list(range(24))
    assert 0 < result.rows[-1][1] < result.rows[0][1] < 1
    assert (result, audit) == science.compute(spec, table(rows))
    shuffled, again = science.compute(spec, table(rows[::-1]))
    assert again["train_key_hash"] == audit["train_key_hash"]
    assert shuffled.rows == result.rows[::-1]
    held, subset = science.compute(spec | {"score_all": False}, table(rows))
    assert len(held.rows) == 6 and not subset["includes_training"]
    assert all(row in result.rows for row in held.rows)
    assert science.compute(spec | {"seed": 9}, table(rows))[1]["train_key_hash"] != audit["train_key_hash"]


def test_stats_and_nonfinite_inputs():
    pytest.importorskip("pandas")
    spec = {"method": "describe", "features": ["x"]}
    result, _ = science.compute(spec, table())
    assert result.rows[0][1:] == pytest.approx((6, 11 / 6, 1.3291601358, 0, 2, 4))
    with pytest.raises(ValueError, match="finite"):
        science.compute(spec, table([*ROWS, (7, "", None, None, None, None)]))


def test_correlation_and_logistic_regression():
    pytest.importorskip("sklearn")
    rows = [(i, "train" if i < 5 else "predict", i, int(i > 2), 1, -2*i) for i in range(6)]
    result, _ = science.compute({"method": "pearson", "features": ["x", "extra"]}, table(rows))
    assert result.rows[0] == pytest.approx((6, -1, 0))
    result, _ = science.compute(MODEL | {"method": "logistic_regression"}, table(rows))
    assert result.rows[0][0] == 5 and .5 < result.rows[0][1] < 1


@pytest.mark.parametrize(("rows", "error"), [
    (ROWS + [ROWS[0]], "unique"), (ROWS[1:-1], "nonempty"),
    (ROWS + [(None, "predict", 3, None, "a", 0)], "unique"),
    (ROWS + [(7, "predict", 3, None, "c", 0)], "unseen"),
    (ROWS + [(7, "other", 3, None, "a", 0)], "split values"),
])
def test_invalid_rows_never_silently_dropped(rows, error):
    pytest.importorskip("sklearn")
    with pytest.raises(ValueError, match=error):
        science.compute(MODEL, table(rows))


def test_missing_dependency_does_not_fallback_to_raw_sql(monkeypatch):
    def missing(*args):
        raise ImportError("private path")
    monkeypatch.setattr(science, "_compute", missing)
    with pytest.raises(ValueError, match="harness-science") as exc:
        science.compute(MODEL, table())
    assert "private" not in str(exc.value)


def test_science_capacity_includes_group_and_target(monkeypatch):
    monkeypatch.setattr(data, "MAX_SCIENCE_CELLS", 6)
    with data.duckdb.connect() as con:
        sql = "SELECT i AS x, i*i AS y, i%2 AS site FROM range(3) t(i)"
        with pytest.raises(FullCsvLimit, match="3 columns.*2 rows"):
            data.run_readonly(con, sql, full_csv=True, science=True)
        limited = data.run_readonly(con, "SELECT x, y FROM (" + sql + ")", full_csv=True, science=True)
        assert limited.row_count == 3 and not limited.capped
        assert data.run_readonly(con, sql, full_csv=True).row_count == 3


def test_bounded_input_gate(tmp_path):
    path = tmp_path / "values.csv"
    path.write_text("x\n1\n2\n", encoding="utf8")
    request = dict(sources=[dict(path=str(path), kind="csv", primary="points")],
                   statements=["select * from range(50001)"], preview=1, rows=None,
                   digests={str(path): file_digest(path)}, science={"method": "describe", "features": ["x"]})
    with pytest.raises(FullCsvLimit, match="row limit"):
        data_sql.execute(request)
    with pytest.raises(ValueError, match="locked"):
        data_sql.execute(request | {"digests": {}})
    with pytest.raises(ValueError, match="may not"):
        data_sql.execute(request | {"statements": ["select * from read_csv('other.csv')"]})
    path.write_text("x\n3\n4\n", encoding="utf8")
    with pytest.raises(ValueError, match="source changed"):
        data_sql.execute(request)


@pytest.mark.asyncio
async def test_science_requires_versioned_task(tmp_path):
    path, _, connect, query = session(tmp_path)
    await connect.execute(call("data.connect", path=str(path)))
    result = await query.execute(call("data.query", sql="select * from sales", science=MODEL))
    assert result.error.code == data.ErrorCode.FORBIDDEN and not result.artifact_refs


@pytest.mark.asyncio
async def test_timeout_and_missing_science_receipt_do_not_write_artifacts(tmp_path, monkeypatch):
    path, store, connect, query = session(tmp_path)
    await connect.execute(call("data.connect", path=str(path)))
    task = SimpleNamespace(capability_ref="data_analysis@4", goal="Describe prices.")
    query._tasks = SimpleNamespace(get=AsyncMock(return_value=task))
    args = call("data.query", sql="select price from sales",
                science={"method": "describe", "features": ["price"]})
    monkeypatch.setattr(data, "SQL_TIMEOUT_SECONDS", 0.001)
    assert (await query.execute(args)).error.code == data.ErrorCode.DEADLINE_EXCEEDED
    monkeypatch.setattr(data, "SQL_TIMEOUT_SECONDS", 120)
    monkeypatch.setattr(data, "query_readonly", AsyncMock(return_value=[dict(
        columns=["price"], row_count=1, capped=False, series_numeric_columns=["price"], csv="price\n1\n")]))
    assert (await query.execute(args)).error.code == data.ErrorCode.TOOL_ERROR
    assert not store.content


@pytest.mark.asyncio
async def test_tampered_science_csv_is_rejected(tmp_path):
    pytest.importorskip("pandas")
    path, store, connect, query = session(tmp_path)
    await connect.execute(call("data.connect", path=str(path)))
    task = SimpleNamespace(scope_id="s1", id="task_1", actor_id="u1", input_refs=[f"file:{path}"],
                           capability_ref="data_analysis@5", goal="Describe prices.")
    query._tasks = SimpleNamespace(get=AsyncMock(return_value=task))
    args = call("data.query", sql="select price from sales",
                science={"method": "describe", "features": ["price"]})
    result = await query.execute(args)
    assert result.error is None
    ref, csv_ref = result.artifact_refs
    writer = BaselineWriter(store._repos, None, store)
    queries, history = await writer._queries(task, [ref])
    assert not queries and [item["query_ref"] for item in history] == [ref]
    reader = AnalysisEvidence(task, store, store._repos.artifacts, [])
    reader.receipts = AsyncMock(return_value={ref: (args, result)})
    reader.tool_args = AsyncMock(return_value=args.args)
    reader._connection_locks = AsyncMock(return_value={str(path): {file_digest(path)}})
    store.content[csv_ref] = store.content[csv_ref].replace(b"12.5", b"12.4")
    with pytest.raises(ValueError, match="science output"):
        await writer._queries(task, [ref])
    with pytest.raises(AnalysisEvidenceError, match="executed calculation"):
        await reader.table(ref)


@pytest.mark.asyncio
async def test_science_is_only_offered_to_versioned_analysis():
    from harness.tools.connectors.reports import AnalysisWriteConnector

    policy = SimpleNamespace(allowed_tools=lambda **kwargs: {"data.query", "artifacts.write"},
                             effective_capability=lambda *args: args[-1])
    catalog = PolicyToolCatalog(policy, [data.DATA_QUERY, AnalysisWriteConnector.spec])
    for version, expected in [(2, False), (4, True), (5, True), (2, False)]:
        task = SimpleNamespace(scope_id="s1", agent_role="main", capability_ref=f"data_analysis@{version}")
        query, write = await catalog.tools_for(task, SimpleNamespace(tool_policy_ref="policy"))
        assert ("science" in query.input_schema["properties"]) == expected
        assert ("number_refs" in write.input_schema["properties"]) == expected


def _effect(rows, **options):
    pytest.importorskip("scipy")
    pytest.importorskip("pandas")
    names = ["group", "x", "y", "z"]
    source = ReadonlyResult(names, rows, len(rows), False, data._to_csv(names, rows))
    return science.compute({"method": "ols", "target": "y", "features": ["x"]} | options, source)


def test_ols_separates_within_group_from_pooled_effects():
    # The higher-baseline sites have lower x. Within each site x increases by one
    # with y differences 1, 3, 5, 7, so the adjusted slope is exactly four.
    rows = [(i, 2*i + t, 100 - 20*i + t*(2*i+1), i) for i in range(4) for t in (0, 1)]
    pooled, _ = _effect(rows)
    assert pooled.rows[1][1] < 0
    result, audit = _effect(rows, within="group", cluster="group")
    assert result.columns[-1] == "within_r_squared"
    assert audit["reference_df"] == audit["residual_df"] == 3
    assert audit["clusters"] == audit["within_groups"] == 4
    assert result.rows[0][0] == "x"
    # Uncorrected variance of the mean difference is sum((d-4)^2)/4^2.
    variance = (20 / 16) * (4 / 3) * (7 / 3)
    assert result.rows[0][1:] == pytest.approx([4, variance**0.5, -2.27586875, 10.27586875,
                                               0.135556833, 8, 64/84])
    assert audit["output_sha256"] == hashlib.sha256(result.csv.encode()).hexdigest()
    rounded, _ = _effect(rows[::-1], within="group", cluster="group", significant_digits=4)
    assert rounded.rows[0][1:] == (4, 1.972, -2.276, 10.28, .1356, 8, .7619)


def test_ols_distinguishes_joint_effects_and_units():
    # Orthogonal, centered regressors with residuals equal to x*z.
    rows = [(0, x, 12 + 2*x - 3*z + x*z, z * 1e6) for x in (-1, 1) for z in (-1, 1)] * 2
    result, audit = _effect(rows, features=["x", "z"])
    assert audit["covariance"] == "HC1" and audit["residual_df"] == 5
    assert [r[0] for r in result.rows] == ["Intercept", "x", "z"]
    for row, beta, scale in zip(result.rows, [12, 2, -3], [1, 1, 1e6], strict=True):
        assert row[1] * scale == pytest.approx(beta)
        assert row[2] * scale == pytest.approx(1 / 5**0.5)
        assert row[-1] == pytest.approx(13/14)


@pytest.mark.parametrize(("options", "reason"), [
    ({"features": ["x", "z"]}, "collinear"),
    ({"within": "group", "features": ["z"]}, "varying"),
    ({"cluster": "group"}, "at least two"),
    ({"features": ["y"]}, "separate outcome"),
    ({"split": "x"}, "no split"),
    ({"significant_digits": 2}, "significant_digits"),
    ({"cluster": "missing"}, "column missing"),
])
def test_ols_rejects_unidentified_and_misspecified_inputs(options, reason):
    rows = [(0, i, i**2, 2) for i in range(8)]
    with pytest.raises(ValueError, match=reason):
        _effect(rows, **options)


def test_ols_refuses_false_precision_and_unverifiable_groups():
    constant = [(g, v, i*i + g, 1) for g, v in enumerate((.1, .2, .7)) for i in range(3)]
    with pytest.raises(ValueError, match="varying"):
        _effect(constant, within="group")
    with pytest.raises(ValueError, match="constant"):
        _effect(constant, within="group", features=["y"], target="x")
    with pytest.raises(ValueError, match="perfectly fitted"):
        _effect([(0, i, i * 3, 1) for i in range(5)])
    with pytest.raises(ValueError, match="missing"):
        _effect([(None, i, i**2, 1) for i in range(5)], within="group")
    with pytest.raises(ValueError, match="finite"):
        _effect([(0, i, float("inf"), 1) for i in range(5)])
    with pytest.raises(ValueError, match="require ols"):
        science.validate_science(MODEL | {"cluster": "part"})


def test_associations_exposes_a_peak_despite_no_linear_trend():
    rows = [(0, x, y, int(x > 3)) for x, y in enumerate((1, 1, 7, 7, 1, 1), 1)]
    result, _ = _effect(rows, method="associations", features=["x", "z"])
    assert result.rows[0][0] == "x"
    assert result.rows[0][1:] == pytest.approx([2, 5, 0, 1, 2, 1, 2, 7, 2, 1])
    assert result.rows[1][5:] == (3, 3, 0, None, 3, 3)


def test_association_bands_preserve_ties_boundaries_and_population():
    rows = [(0, x, x * 2, 0) for x in [1.01234] * 8 + [1.013, 1.014, 1.015]]
    result, _ = _effect(rows[::-1], method="associations", significant_digits=3)
    row = dict(zip(result.columns, result.rows[0], strict=True))
    assert row["low_max"] == 1.01234 and row["high_min"] == 1.014
    assert (row["low_n"], row["mid_n"], row["high_n"]) == (8, 1, 2)
    assert row["low_mean"] == 2.02
    with pytest.raises(ValueError, match="constant"):
        _effect(rows, method="associations", features=["z"])
    with pytest.raises(ValueError, match="separate target"):
        _effect(rows, method="associations", features=["y"])
    with pytest.raises(ValueError, match="separate target"):
        _effect(rows, method="associations", split="group")
    with pytest.raises(ValueError, match=r"features \(one-based\) 2;"):
        _effect([*rows, (0, 4, 9, None)], method="associations", features=["x", "z"])
    with pytest.raises(ValueError, match="finite values in target"):
        _effect([*rows, (0, 4, None, 1)], method="associations")


def test_rank_tests_handle_ties_and_adjust_the_whole_family():
    rows = [(name, 0, y, 0) for name, ys in (("A", [1]*5), ("B", [1]*5), ("C", [7]*5)) for y in ys]
    result, _ = _effect(rows, method="group_test", features=["group"], significant_digits=9)
    ab, ac, bc = (dict(zip(result.columns, row)) for row in result.rows)
    assert (ac["a"], ac["b"], ac["n_a"], ac["n_b"]) == ("A", "C", 5, 5)
    assert ab["dunn_z"] == 0 and ab["holm_p"] == 1
    assert ac["kruskal_h"] == pytest.approx(14) and ac["df"] == 2 and ac["eta2_h"] == 1
    # Global ranks 5.5 and 13, pooled variance 187.5 / 14.
    assert ac["dunn_z"] == pytest.approx(-(10.5 ** 0.5))
    assert bc["holm_p"] == ac["holm_p"] == pytest.approx(3 * ac["p_value"])
    assert result.rows == _effect(rows[::-1], method="group_test", features=["group"], significant_digits=9)[0].rows
    with pytest.raises(ValueError, match="independent groups"):
        _effect(rows[:-1], method="group_test", features=["group"])
    with pytest.raises(ValueError, match="varying target"):
        _effect(rows[:10], method="group_test", features=["group"])
    with pytest.raises(ValueError, match="nonempty"):
        _effect(rows + [(None, 0, 4, 0)], method="group_test", features=["group"])


def test_correlations_include_predictor_pairs_without_repeating_the_diagonal():
    pytest.importorskip("scipy")
    pytest.importorskip("pandas")
    rows = [(i, i*i, -i) for i in range(1, 10)]
    names = ["x", "y", "z"]
    source = ReadonlyResult(names, rows, len(rows), False, data._to_csv(names, rows))
    result, _ = science.compute({"method": "correlations", "features": names}, source)
    xy, xz, yz = (dict(zip(result.columns, row)) for row in result.rows)
    assert [(r["a"], r["b"]) for r in (xy, xz, yz)] == [("x", "y"), ("x", "z"), ("y", "z")]
    assert xy["pearson_r"] < xy["spearman_rho"] == 1
    assert xz["pearson_r"] == -1 and yz["spearman_rho"] == -1
    assert xy["pearson_p"] < xy["pearson_holm_p"] == pytest.approx(2 * xy["pearson_p"], rel=1e-5)
    with pytest.raises(ValueError, match="2-10"):
        science.compute({"method": "correlations", "features": ["x"]}, source)
