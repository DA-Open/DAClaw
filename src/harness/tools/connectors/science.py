"""Bounded declarations for the optional Python stage of a locked query."""
from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import math
import sys
import warnings
from typing import Annotated, Literal

from pydantic import BaseModel, Field, ValidationError

from ...contracts import canonical_hash

MAX_SCIENCE_FEATURES = 32
Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\r\n\x00]+$")]


class CohortWindow(BaseModel, extra="forbid", strict=True):
    start: Name
    end: Name
    active_on: Name
    observed: Name
    candidate: Name


class Science(BaseModel, extra="forbid", strict=True, allow_inf_nan=False):
    """Locked data_analysis only. Use complete ordered SQL rows with finite numeric features.
    describe or pearson (two features) use only features. Associations compares a target
    across bands of each predictor separately. OLS uses a target and optional
    within/cluster columns for inference. Prediction models need key, target and either
    split ('train'/'predict' column, predicts only predict rows) or test_size (random holdout,
    only held-out rows unless score_all). Return keep columns (default key) then output.
    paired_window compares complete daily totals before and after one event per key.
    stratified compares binary exposures within groups, optionally from dated long rows.
    distribution summarizes numeric features, optionally by one group column.
    group_test compares one categorical feature against a numeric target.
    diagnostics adds pairwise contrasts to group_test or sensitivity checks to OLS.
    correlations compares all numeric feature pairs without a target.
    For class probability set probability_for to a SQL column holding each desired class.
    Optional weights average [prediction, *components] by row (weights must sum to one)."""

    method: Literal["describe", "distribution", "pearson", "associations", "group_test", "correlations", "ols",
                    "stratified", "paired_window", "gaussian_nb", "logistic_regression", "linear_regression"]
    features: list[Name] = Field(min_length=1, max_length=MAX_SCIENCE_FEATURES)
    key: Name | None = None
    target: Name | None = None
    significant_digits: int | None = Field(default=None, ge=3, le=12)
    group: Name | None = None
    day: Name | None = None
    window_days: int | None = Field(default=None, ge=1, le=366)
    event_policy: Literal["single", "first_isolated"] | None = None
    window: CohortWindow | None = None
    uptake: float | None = Field(default=None, ge=0, le=1)
    diagnostics: bool | None = None
    within: Name | None = None
    cluster: Name | None = None
    split: Name | None = None
    test_size: float | None = Field(default=None, gt=0, lt=1)
    score_all: bool = False
    seed: int = Field(default=0, ge=0, le=4294967295)
    keep: list[Name] = Field(default_factory=list, max_length=32)
    output: Name = "prediction"
    probability_for: Name | None = None
    calibrate_sigmoid: bool = False
    var_smoothing: float = Field(default=1e-9, gt=0, le=1)
    components: list[Name] = Field(default_factory=list, max_length=8)
    weights: list[Annotated[float, Field(ge=0, le=1)]] = Field(default_factory=list, max_length=9)


def validate_science(raw):
    try:
        spec = Science.model_validate(raw)
    except ValidationError as exc:
        issue = exc.errors(include_input=False)[0]
        field = ".".join(map(str, issue["loc"]))[:128]
        hint = ("; supply the SQL column name containing the desired label for each row"
                if field == "probability_for" else "")
        raise ValueError(f"invalid science field {field}: {issue['msg']}{hint}") from None
    supplied = spec.model_fields_set
    if len(set(spec.features)) != len(spec.features):
        raise ValueError("science features must be distinct")
    if spec.method == "paired_window":
        roles = [spec.key, spec.day, spec.group, *spec.features]
        if (not all(roles) or len(set(roles)) != len(roles) or not spec.window_days
                or supplied - {"method", "key", "day", "group", "window_days", "event_policy",
                                 "features", "significant_digits"}):
            raise ValueError("paired_window needs distinct key, day, group, additive features and window_days")
        return spec
    if supplied & {"day", "window_days", "event_policy"}:
        raise ValueError("day, window_days and event_policy require paired_window")
    if "window" in supplied and (spec.method != "stratified" or not spec.window):
        raise ValueError("window requires stratified and a declared cohort")
    if "uptake" in supplied and spec.method != "stratified":
        raise ValueError("uptake requires stratified")
    if spec.method == "distribution":
        if spec.group in spec.features or supplied - {"method", "features", "group", "significant_digits"}:
            raise ValueError("distribution needs numeric features, optional separate group and significant_digits")
        return spec
    if spec.method == "stratified":
        roles = [spec.key, spec.group, spec.target, *spec.features]
        if w := spec.window:
            roles.extend([w.active_on, w.observed, w.candidate])
            if len(spec.features) != 1 or _day(w.start) >= _day(w.end):
                raise ValueError("window requires start < end and features:[last exposure date column]")
        if (not all(roles) or len(set(roles)) != len(roles)
                or supplied - {"method", "key", "group", "target", "features", "significant_digits", "uptake",
                                    "diagnostics", "window"}):
            raise ValueError("stratified needs distinct key, group, target and binary features")
        return spec
    if "group" in supplied:
        raise ValueError("group requires distribution or stratified")
    if "diagnostics" in supplied and spec.method not in {"ols", "group_test"}:
        raise ValueError("diagnostics requires ols, group_test or stratified")
    if spec.method == "correlations":
        if not 2 <= len(spec.features) <= 10 or supplied - {"method", "features", "significant_digits"}:
            raise ValueError("correlations needs 2-10 numeric features and optional significant_digits")
        return spec
    if spec.method == "group_test" and len(spec.features) != 1:
        raise ValueError("group_test needs one categorical feature")
    if spec.method in {"group_test", "associations"}:
        if not spec.target or spec.target in spec.features or supplied - {
            "method", "features", "target", "significant_digits", "diagnostics"
        }:
            raise ValueError(f"{spec.method} needs a separate target, features and optional significant_digits")
        return spec
    if spec.method == "ols":
        if not spec.target or supplied - {
            "method", "features", "target", "within", "cluster", "significant_digits", "diagnostics"
        }:
            raise ValueError("ols needs target, features and optional within or cluster columns, no split")
        if (spec.target in spec.features or "Intercept" in spec.features
                or {spec.within, spec.cluster} & {spec.target, *spec.features}):
            raise ValueError("separate outcome, predictors and group labels; Intercept is reserved")
        return spec
    if supplied & {"within", "cluster"}:
        raise ValueError("within and cluster require ols")
    if "significant_digits" in supplied:
        raise ValueError("significant_digits requires ols, associations, correlations, group_test, "
                         "paired_window, stratified or distribution")
    if spec.method in {"describe", "pearson"}:
        if supplied - {"method", "features"} or (spec.method == "pearson" and len(spec.features) != 2):
            raise ValueError("statistics use only features; pearson requires two columns")
        return spec
    if not spec.key or not spec.target or bool(spec.split) == bool(spec.test_size):
        raise ValueError("models require key, target and exactly one of split or test_size")
    if spec.score_all and not spec.test_size:
        raise ValueError("score_all requires a random holdout")
    roles = [spec.key, spec.target, *spec.features] + ([spec.split] if spec.split else [])
    if len(set(roles)) != len(roles):
        raise ValueError("key, target, split and features must be disjoint")
    if "var_smoothing" in supplied and spec.method != "gaussian_nb":
        raise ValueError("var_smoothing is only supported for gaussian_nb")
    if spec.method == "linear_regression" and (spec.probability_for or spec.calibrate_sigmoid):
        raise ValueError("probabilities require a classifier")
    if spec.components or spec.weights:
        if spec.target in spec.components or len(set(spec.components)) != len(spec.components):
            raise ValueError("components must be distinct and exclude the target")
        if (not spec.components or len(spec.weights) != len(spec.components) + 1
                or not math.isclose(sum(spec.weights), 1.0) or not spec.weights[0]
                or (not spec.probability_for and spec.method != "linear_regression")):
            raise ValueError("weights must sum to one and cover a numeric prediction then each component")
    return spec


def _matrix(frame, np):
    try:
        # DuckDB can return the same exact value as an integer, DECIMAL or numeric text.
        # Check before conversion so adjacent large values cannot silently collapse.
        for value in frame.to_numpy().flat:
            if isinstance(value, bool) or (isinstance(value, int) and abs(value) > 2**53):
                raise ValueError
            if isinstance(value, (Decimal, str)):
                number = Decimal(value)
                if number.is_finite() and number.copy_abs() > 2**53:
                    raise ValueError
        values = frame.to_numpy(dtype=float)
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        raise ValueError("use numeric columns within float precision; explicitly cast flags to integers") from None
    finite = np.isfinite(values)
    if not finite.all():
        # Identify bad predictors by position without echoing raw input data.
        if values.ndim == 2:
            indices = np.flatnonzero(~finite.all(axis=0)) + 1
            affected = "features (one-based) " + ", ".join(map(str, indices))
        else:
            affected = "target"
        raise ValueError(f"science requires finite values in {affected}; check parsing and handle missing "
                         "data explicitly in SQL. Report exclusions.")
    return values


def _labels(series):
    if series.isna().any() or any(
        not str(v).strip() or len(str(v)) > 256 or any(c in str(v) for c in "\r\n\x00")
        or (isinstance(v, float) and not math.isfinite(v)) for v in series
    ):
        raise ValueError("class labels must be nonempty and at most 256 characters")
    return series.astype(str).to_numpy()


def _predict(spec, frame, x, np, audit):
    from sklearn.calibration import CalibratedClassifierCV
    from sklearn.linear_model import LinearRegression, LogisticRegression
    from sklearn.model_selection import train_test_split
    from sklearn.naive_bayes import GaussianNB

    keys = frame[spec.key]
    if keys.isna().any() or keys.astype(str).duplicated().any() or any(not str(k).strip() for k in keys):
        raise ValueError("science requires a unique nonblank key across all rows")
    # Fit in stable key order, then scatter scores in original SQL row order.
    try:
        order = keys.sort_values().index.to_numpy()
    except TypeError:
        raise ValueError("use a sortable scalar key") from None
    if spec.split:
        split = frame[spec.split]
        if not split.isin(["train", "predict"]).all():
            raise ValueError("split values must be train or predict")
        train = order[split.iloc[order].to_numpy() == "train"]
        score = np.flatnonzero(split == "predict")
    else:
        train, held = train_test_split(order, test_size=spec.test_size, random_state=spec.seed)
        score = np.arange(len(x)) if spec.score_all else np.sort(held)
    if len(train) < 2 or not len(score):
        raise ValueError("need at least two training rows and a nonempty prediction set")
    audit.update(train_rows=len(train), scored_rows=len(score), includes_training=spec.score_all,
                 train_key_hash=canonical_hash(keys.iloc[train].astype(str).tolist()),
                 scored_key_hash=canonical_hash(keys.iloc[score].astype(str).tolist()))
    y = frame[spec.target].iloc[train]
    if spec.method == "linear_regression":
        y = _matrix(y, np)
        model = LinearRegression(n_jobs=1)
    else:
        y = _labels(y)
        classes, counts = np.unique(y, return_counts=True)
        if not 2 <= len(classes) <= 64:
            raise ValueError("training requires 2 to 64 classes")
        if spec.test_size and set(_labels(frame[spec.target])) != set(classes):
            raise ValueError("holdout removed a class; provide an explicit split with full training coverage")
        if len(x) * len(classes) * x.shape[1] > 12_000_000:
            raise ValueError("reduce rows, features or classes for this fit")
        audit["class_count"] = len(classes)
        model = (GaussianNB(var_smoothing=spec.var_smoothing) if spec.method == "gaussian_nb"
                 else LogisticRegression(random_state=spec.seed, max_iter=500))
        if spec.calibrate_sigmoid:
            if counts.min() < 3:
                raise ValueError("sigmoid calibration needs at least three training rows per class")
            audit["calibration_folds"] = 3
            model = CalibratedClassifierCV(model, method="sigmoid", cv=3, n_jobs=1)
    model.fit(x[train], y)
    selected = frame.iloc[score]
    if spec.probability_for:
        labels = _labels(selected[spec.probability_for])
        positions = {label: i for i, label in enumerate(model.classes_)}
        if any(label not in positions for label in labels):
            raise ValueError("probability requested for an unseen training class")
        probabilities = model.predict_proba(x[score])
        prediction = probabilities[np.arange(len(score)), [positions[label] for label in labels]]
    else:
        prediction = model.predict(x[score])
    if spec.weights:
        prediction = np.column_stack([prediction, _matrix(selected[spec.components], np)]) @ spec.weights
    if prediction.dtype.kind in "fiu" and not np.isfinite(prediction).all():
        raise ValueError("model produced non-finite predictions")
    keep = spec.keep or [spec.key]
    return [*keep, spec.output], [(*row, pred) for row, pred in zip(
        selected[keep].itertuples(index=False, name=None), prediction.tolist(), strict=True)]


def _rounded(value, digits):
    if value is None:
        return None
    number = float(f"{value:.{digits}g}") if digits else float(value)
    if not math.isfinite(number):
        raise ValueError("statistics are not finite; check scales")
    return number


def _distribution(spec, frame, x, np):
    from scipy.stats import t

    labels = _labels(frame[spec.group]) if spec.group else None
    names = np.unique(labels) if labels is not None else [None]
    if len(names) > 10:
        raise ValueError("distribution supports at most 10 groups; aggregate or filter explicitly in SQL")
    columns = ["period", "feature"] + (["group"] if spec.group else []) + ["n"]
    measures = ["mean", "sample_std", "mean_lower95", "mean_upper95", "p05", "q1", "median", "q3",
                "p95", "iqr", "outlier_n", "trimmed_mean_10pct"]
    digits = spec.significant_digits or 6
    rows = []
    for name in names:
        sample = x if name is None else x[labels == name]
        n = len(sample)
        trim = n // 10
        critical = t.ppf(.975, n - 1) / math.sqrt(n) if n > 1 else None
        for feature, values in zip(spec.features, sample.T, strict=True):
            key = (feature, feature, n) if name is None else (f"sample_{len(rows) + 1}", feature, str(name), n)
            if n == 1:
                rows.append((*key, *([None] * len(measures))))
                continue
            ordered = np.sort(values)
            mean = ordered.mean()
            sd = ordered.std(ddof=1) if ordered[0] != ordered[-1] else 0.0
            low = high = None
            if sd:
                margin = critical * sd
                low, high = mean - margin, mean + margin
            p05, q1, median, q3, p95 = np.quantile(ordered, [.05, .25, .5, .75, .95])
            iqr = q3 - q1
            outside = np.count_nonzero((ordered < q1 - 1.5 * iqr) | (ordered > q3 + 1.5 * iqr))
            stats = (mean, sd, low, high, p05, q1, median, q3, p95, iqr)
            rows.append((*key, *(_rounded(v, digits) for v in stats), int(outside),
                         _rounded(ordered[trim:n - trim].mean(), digits)))
    return columns + measures, rows


def _contrast(a, b):
    """Cliff's delta and the unadjusted Welch interval for two sorted independent samples."""
    from scipy.stats import t

    # Count strict wins and losses without materializing an n_a by n_b matrix.
    wins = b.searchsorted(a, side="left").sum()
    losses = (len(b) - b.searchsorted(a, side="right")).sum()
    delta = (wins - losses) / (len(a) * len(b))
    difference = a.mean() - b.mean()
    va, vb = (x.var(ddof=1) / len(x) if x[0] != x[-1] else 0.0 for x in (a, b))
    variance = va + vb
    if not variance:
        return delta, difference, None, None
    df = 1 / ((va / variance)**2 / (len(a) - 1) + (vb / variance)**2 / (len(b) - 1))
    margin = t.ppf(.975, df) * math.sqrt(variance)
    return delta, difference, difference - margin, difference + margin


def _pair_tests(spec, frame, np):
    """One independent sample per group, or a complete numeric correlation panel."""
    from itertools import combinations
    from scipy.stats import kruskal, norm, pearsonr, rankdata, spearmanr

    contrasts = []
    if spec.method == "group_test":
        values = _matrix(frame[spec.target], np)
        labels = _labels(frame[spec.features[0]])
        names, counts = np.unique(labels, return_counts=True)
        if not 2 <= len(names) <= 10 or counts.min() < 5:
            raise ValueError("group_test needs 2-10 independent groups of at least 5 rows each; "
                             "use distribution with group:category and features:[target] for sparse groups")
        if values.min() == values.max():
            raise ValueError("group_test needs a varying target")
        groups = [values[labels == name] for name in names]
        if spec.diagnostics:
            contrasts = [_contrast(a, b) for a, b in combinations(map(np.sort, groups), 2)]
        h, p = kruskal(*groups)
        df = len(names) - 1
        eta = (h - df) / (len(values) - len(names))
        # Dunn compares mean ranks in the full sample. Sample variance of
        # pooled midranks includes the tie correction, even for tied pairs.
        pooled = rankdata(values)
        variance = pooled.var(ddof=1)
        means = [pooled[labels == name].mean() for name in names]
        columns = ["n_a", "n_b", "kruskal_h", "df", "kruskal_p", "eta2_h", "dunn_z", "p_value"]
        rows = []
        for i, j in combinations(range(len(names)), 2):
            na, nb = int(counts[i]), int(counts[j])
            z = (means[i] - means[j]) / math.sqrt(variance * (1 / na + 1 / nb))
            rows.append((na, nb, h, df, p, eta, z, 2 * norm.sf(abs(z))))
    else:
        names = spec.features
        x = _matrix(frame[names], np)
        if len(x) < 3 or (x.min(axis=0) == x.max(axis=0)).any():
            raise ValueError("correlations needs at least three rows and varying features")
        columns = ["n", "pearson_r", "pearson_p", "spearman_rho", "spearman_p"]
        rows = [(len(x), *pearsonr(a, b), *spearmanr(a, b)) for a, b in combinations(x.T, 2)]

    # Holm step-down over the full set of pairs, before rounding. Each family
    # has its own adjustment, never pool omnibus and pairwise tests.
    table = np.asarray(rows, dtype=float)
    if not np.isfinite(table).all():
        raise ValueError("pairwise tests are not finite; check scales and variation")
    for name in ("p_value",) if spec.method == "group_test" else ("pearson_p", "spearman_p"):
        raw = table[:, columns.index(name)]
        order = np.argsort(raw)
        adjusted = np.empty_like(raw)
        adjusted[order] = np.minimum(1, np.maximum.accumulate(raw[order] * np.arange(len(raw), 0, -1)))
        table = np.column_stack((table, adjusted))
        columns.append("holm_p" if name == "p_value" else name.replace("_p", "_holm_p"))
    digits = spec.significant_digits or 6
    result = []
    for i, ((a, b), row) in enumerate(zip(combinations(names, 2), table, strict=True), 1):
        numbers = [int(v) if k in {"n", "n_a", "n_b", "df"} else _rounded(v, digits)
                   for k, v in zip(columns, row, strict=True)]
        if contrasts:
            numbers.extend(_rounded(v, digits) for v in contrasts[i - 1])
        result.append((f"pair_{i}", str(a), str(b), *numbers))
    if contrasts:
        columns.extend(["cliffs_delta", "mean_diff", "welch_lower95", "welch_upper95"])
    return ["period", "a", "b", *columns], result


def _associations(spec, frame, x, np):
    """Marginal relationships on the same rows. Never split identical predictor values."""
    from scipy.stats import pearsonr

    y = _matrix(frame[spec.target], np)
    if y.min() == y.max():
        raise ValueError("associations require a varying target")
    rows = []
    for name, values in zip(spec.features, x.T, strict=True):
        levels, counts = np.unique(values, return_counts=True)
        if len(levels) < 2:
            raise ValueError("associations require varying predictors; omit constant columns")
        # Nearest feasible thirds, keeping at least one distinct level in each band.
        if len(levels) == 2:
            low, high = levels
        else:
            ends = counts.cumsum()
            left = int(np.argmin(abs(ends[:-2] - len(y) / 3)))
            right = left + 1 + int(np.argmin(abs(ends[left + 1:-1] - 2 * len(y) / 3)))
            low, high = levels[left], levels[right + 1]
        r, p = pearsonr(values, y)
        if not np.isfinite([r, p]).all():
            raise ValueError("association statistics are not finite")
        # Keep cutoffs exact. A rounded boundary could change group membership.
        digits = spec.significant_digits or 5
        stats = [float(f"{v:.{digits}g}") for v in (r, p)]
        for mask in (values <= low, (values > low) & (values < high), values >= high):
            count = int(mask.sum())
            stats.extend([count, float(f"{y[mask].mean():.{digits}g}") if count else None])
        rows.append((name, float(low), float(high), *stats))
    return ["period", "low_max", "high_min", "pearson_r", "p_value",
            "low_n", "low_mean", "mid_n", "mid_mean", "high_n", "high_mean"], rows


def _ols(spec, frame, x, np, audit):
    """Coefficient table for explanatory work. This is not a prediction split."""
    from scipy.stats import t

    y = _matrix(frame[spec.target], np)
    n = len(x)
    terms = list(spec.features)

    def groups(name):
        series = frame[name]
        if series.isna().any() or any(not isinstance(v, (str, int, float)) or not str(v).strip() for v in series):
            raise ValueError("OLS group labels must not be missing")
        return series.groupby(series, sort=False).ngroup().to_numpy(dtype=int)

    if spec.within:
        # Absorb one fixed effect without constructing a dense dummy matrix.
        ids = groups(spec.within)
        counts = np.bincount(ids)
        # Subtract an observed value first: a group constant such as 0.1 must
        # stay exactly zero after centering, even when its sum is inexact.
        first = np.unique(ids, return_index=True)[1]
        for col in [y, *x.T]:
            col -= col[first][ids]
            col -= (np.bincount(ids, weights=col) / counts)[ids]
        absorbed = len(counts)
        audit["within_groups"] = absorbed
    else:
        terms.insert(0, "Intercept")
        x = np.column_stack((np.ones(n), x))
        absorbed = 0
    df = n - len(terms) - absorbed
    if df <= 0:
        raise ValueError("OLS needs more rows than fitted parameters including absorbed groups")
    # Scale before testing rank so changes of units do not drop predictors.
    scale = np.linalg.norm(x, axis=0)
    if not scale.all() or not np.isfinite(scale).all():
        raise ValueError("OLS needs varying features after adjustment")
    try:
        u, s, vt = np.linalg.svd(x / scale, full_matrices=False)
    except np.linalg.LinAlgError:
        raise ValueError("OLS decomposition failed; check scales and collinearity") from None
    if s[-1] <= s[0] * max(x.shape) * np.finfo(float).eps:
        raise ValueError("OLS features are collinear; remove redundant terms or a reference category")
    inverse = ((vt.T / s) @ u.T) / scale[:, None]
    beta = inverse @ y
    residual = y - x @ beta
    total = np.sum((y - y.mean()) ** 2)
    rss = residual @ residual
    if not total or rss <= np.finfo(float).eps * total:
        raise ValueError("OLS uncertainty undefined for constant or perfectly fitted outcomes")
    influence = inverse * residual
    if spec.cluster:
        cluster_ids = groups(spec.cluster)
        count = int(cluster_ids.max()) + 1
        if count < 2:
            raise ValueError("clustered OLS requires at least two independent groups")
        influence = np.stack([np.bincount(cluster_ids, weights=row) for row in influence])
        correction = count / (count - 1) * (n - 1) / df
        reference_df = count - 1
        audit.update(covariance="CR1", clusters=count)
    else:
        correction, reference_df = n / df, df
        audit["covariance"] = "HC1"
    audit.update(residual_df=df, reference_df=reference_df)
    se = np.sqrt(correction * np.sum(influence ** 2, axis=1))
    if not se.all():
        raise ValueError("OLS standard errors are degenerate; check group and feature support")
    margin = t.ppf(0.975, reference_df) * se
    p = 2 * t.sf(np.abs(beta / se), reference_df)
    values = np.column_stack((beta, se, beta - margin, beta + margin, p))
    r2 = 1 - float(rss / total)
    if not math.isfinite(r2) or not np.isfinite(values).all():
        raise ValueError("OLS statistics are not finite")
    if digits := spec.significant_digits:
        # Round the evidence cells themselves so the report can cite them exactly.
        values = np.array([[float(f"{v:.{digits}g}") for v in row] for row in values])
        r2 = float(f"{r2:.{digits}g}")
    fit = "within_r_squared" if spec.within else "r_squared"
    columns = ["period", "coefficient", "std_error", "lower95", "upper95", "p_value", "n", fit]
    rows = [(term, *stats, n, r2) for term, stats in zip(terms, values.tolist(), strict=True)]
    if spec.diagnostics:
        # The fixed-effect projection is orthogonal to the demeaned design.
        # Its diagonal is 1/group size, even if clustering uses different labels.
        leverage = np.sum(u**2, axis=1)
        if spec.within:
            leverage += 1 / counts[ids]
        max_leverage = min(1.0, float(leverage.max()))
        # Exact delete-one changes from the existing fit. At unit leverage
        # a refit loses rank, so there is no maximum over all deletions.
        changes = None
        if 1 - max_leverage > n * np.finfo(float).eps:
            changes = np.max(np.abs(inverse * (residual / (1 - leverage))), axis=1)
        # Centered predictor SS times diag((X'X)^-1), conditional on any fixed effects.
        vifs = np.sum((x - x.mean(axis=0))**2, axis=0) * np.sum(inverse**2, axis=1)
        rmse = math.sqrt(rss / n)
        mae = np.abs(residual).mean()
        columns.extend(["vif", "rmse", "residual_mae", "max_leverage", "max_abs_coef_change"])
        for i, row in enumerate(rows):
            vif = None if terms[i] == "Intercept" else vifs[i]
            diagnostics = (vif, rmse, mae, max_leverage, None if changes is None else changes[i])
            rows[i] = (*row, *(_rounded(v, spec.significant_digits) for v in diagnostics))
    return columns, rows


def _day(value):
    """Only calendar days. Never silently truncate instants or guess time zones."""
    try:
        parsed = date.fromisoformat(str(value))
    except ValueError:
        raise ValueError("use a valid ISO date (YYYY-MM-DD), cast timestamps after choosing a timezone") from None
    if parsed.isoformat() != str(value):
        raise ValueError("expected ISO date YYYY-MM-DD")
    return parsed.toordinal()


def _paired_window(spec, frame, np):
    """One event per entity. Exclude its day and require complete observed days per measure."""
    from scipy.stats import t

    units = {}
    events = {}
    days = spec.window_days
    flags = frame[spec.group]
    labels = dict(zip(flags.dropna().index, _labels(flags.dropna())))
    for i, (key, day) in enumerate(zip(_labels(frame[spec.key]), frame[spec.day], strict=True)):
        when = _day(day)
        timeline = units.setdefault(key, {})
        if when in timeline:
            raise ValueError("duplicate key-day: aggregate daily and mark conflicting events mixed")
        timeline[when] = i
        if i in labels:
            events.setdefault(key, []).append((when, labels[i]))
    mixed = repeated = from_repeats = 0
    by_direction = {}
    for key in sorted(events):
        anchors = sorted(events[key])
        selected = None
        if spec.event_policy == "first_isolated":
            # Decide on dates alone, before examining coverage or outcomes. Neighboring
            # anchors, including conflicts, must have nonoverlapping comparison windows.
            for i, (when, label) in enumerate(anchors):
                if (label.casefold() != "mixed"
                        and (not i or when - anchors[i - 1][0] > 2 * days)
                        and (i + 1 == len(anchors) or anchors[i + 1][0] - when > 2 * days)):
                    selected = (when, label)
                    from_repeats += int(len(anchors) > 1)
                    break
        elif len(anchors) == 1 and anchors[0][1].casefold() != "mixed":
            selected = anchors[0]
        if selected is None:
            directions = {label.casefold() for _, label in anchors}
            if "mixed" in directions or len(directions) > 1:
                mixed += 1
            else:
                repeated += 1
            continue
        when, label = selected
        timeline = units[key]
        pairs = by_direction.setdefault(label, [])
        indices = ([timeline.get(when + i) for i in range(-days, days + 1) if i]
                   if len(timeline) >= 2 * days + 1 else [])
        pairs.append(indices if indices and None not in indices else None)
    if len(by_direction) > 32:
        raise ValueError("use at most 32 distinct event directions")
    event_days = sum(map(len, events.values()))
    rows = []
    for feature in spec.features:
        series = frame[feature].dropna()
        values = dict(zip(series.index, _matrix(series, np), strict=True))
        for label in sorted(by_direction) or [None]:
            pairs = by_direction.get(label, [])
            totals = [(math.fsum(values[i] for i in ids[:days]), math.fsum(values[i] for i in ids[days:]))
                      for ids in pairs if ids and all(i in values for i in ids)]
            n = len(totals)
            before = after = change = low = high = None
            if n:
                before = math.fsum(a for a, _ in totals) / n
                after = math.fsum(b for _, b in totals) / n
                delta = [b - a for a, b in totals]
                change = math.fsum(delta) / n
                if n > 1 and (sd := np.std(delta, ddof=1)):
                    margin = t.ppf(.975, n - 1) * sd / math.sqrt(n)
                    low, high = change - margin, change + margin
            period = f"{feature} | {label or 'no eligible event'} | {days}d each side"
            rows.append((period, feature, label, days, len(units), len(units) - len(events), mixed, repeated,
                         event_days, from_repeats, len(pairs), len(pairs) - n, n,
                         *(_rounded(x, spec.significant_digits)
                           for x in (before, after, change, low, high))))
    return ["period", "measure", "direction", "window_days", "subjects", "no_event", "mixed", "repeated",
            "event_days", "selected_from_repeats", "candidates", "incomplete", "paired_n",
            "mean_before", "mean_after", "mean_change",
            "lower95", "upper95"], rows


def _window_cohort(spec, frame):
    """Convert a complete long roster into a bounded, shared comparison set."""
    w = spec.window
    start, end = _day(w.start), _day(w.end)
    columns = [spec.group, spec.target, w.active_on, w.observed, w.candidate, spec.features[0]]
    if any(name not in frame for name in columns):
        raise ValueError("science column missing from SQL result for window: project all cohort fields")
    subjects, seen, exposed, conflicts = {}, set(), {}, set()
    labels = frame[w.candidate].dropna()
    names = dict(zip(labels.index, _labels(labels), strict=True))
    rows = frame[columns].itertuples(index=False, name=None)
    for i, (key, record) in enumerate(zip(_labels(frame[spec.key]), rows, strict=True)):
        band, outcome, active, tracked, _, used = record
        if tracked is not None and (isinstance(tracked, bool) or tracked not in (0, 1)):
            raise ValueError("observed must be 1 for complete tracking, 0 or NULL otherwise")
        active = _day(active) if active is not None else None
        used = _day(used) if used is not None else None
        if any(v is not None and v >= end for v in (active, used)):
            raise ValueError("window needs last dates as of the exclusive end: later snapshots cannot show nonuse")
        state = (band, outcome, active, tracked)
        if key in subjects and subjects[key][1] != state:
            raise ValueError("each key needs one baseline, outcome, last activity and tracking status")
        subjects.setdefault(key, (i, state))
        name = names.get(i)
        if (key, name) in seen:
            raise ValueError("aggregate to one row per key and candidate before comparing")
        seen.add((key, name))
        if name is None and used is not None:
            raise ValueError("a dated exposure requires a candidate")
        if name is not None:
            if tracked == 1 and used is None:
                raise ValueError("unknown use date: supply a date or mark the key unobserved")
            exposed.setdefault(name, set())
        if used is not None and used >= start:
            if tracked != 1:
                raise ValueError("a dated exposure requires a candidate and confirmed tracking")
            if active is None or used > active:
                conflicts.add(key)
            exposed[name].add(key)

    unknown = outside = unobserved = 0
    eligible = []
    for key in sorted(subjects):
        i, (_, _, active, tracked) = subjects[key]
        if active is None:
            unknown += 1
        elif active < start:
            outside += 1
        elif tracked != 1:
            unobserved += 1
        else:
            eligible.append((key, i))
    if not eligible or not exposed:
        raise ValueError("no observed active cohort or no candidates: check coverage and report the limitation")
    if len(exposed) > 256 or len(eligible) * len(exposed) > 1_000_000:
        raise ValueError("use at most 256 candidates and one million key-candidate pairs")
    # Candidate values stay separate from input column names, including collisions with key or score.
    subset = frame.loc[[i for _, i in eligible], [spec.key, spec.group, spec.target]].reset_index(drop=True)
    flags = {name: [int(key in exposed[name]) for key, _ in eligible] for name in sorted(exposed)}
    counts = (len(subjects), unknown, outside, len(eligible) + unobserved, unobserved, len(conflicts),
              sum(key in conflicts for key, _ in eligible))
    return subset, flags, counts


def _stratified(spec, frame, np):
    """Direct standardization on common support. Weights condition on observed stratum sizes."""
    from scipy.stats import t

    if spec.window:
        frame, flags, counts = _window_cohort(spec, frame)
    if len(set(_labels(frame[spec.key]))) != len(frame):
        raise ValueError("stratified requires one row per eligible key")
    y = _matrix(frame[spec.target], np)
    names, groups = np.unique(_labels(frame[spec.group]), return_inverse=True)
    if len(names) > 32:
        raise ValueError("use at most 32 pre-exposure strata")
    rows = []
    comparable = []
    for name in (flags if spec.window else spec.features):
        if spec.window:
            known = np.ones(len(frame), dtype=bool)
            x = np.asarray(flags[name])
        else:
            known = frame[name].notna().to_numpy()
            x = _matrix(frame.loc[known, name], np)
        if not np.isin(x, [0, 1]).all():
            raise ValueError("stratified features must be 0, 1 or NULL for unknown")
        values, strata = y[known], groups[known]
        yes, no = x == 1, x == 0
        raw = values[yes].mean() - values[no].mean() if yes.any() and no.any() else None
        cells = []
        overlap = np.zeros(len(x), dtype=bool)
        for group in np.unique(strata):
            selected = strata == group
            a, b = values[selected & yes], values[selected & no]
            if len(a) and len(b):
                overlap |= selected
                cells.append((a, b))
        n = int(overlap.sum())
        pooled = adjusted = low = high = None
        if n:
            pooled = values[overlap & yes].mean() - values[overlap & no].mean()
            adjusted = math.fsum((len(a) + len(b)) / n * (a.mean() - b.mean()) for a, b in cells)
            # Welch-Satterthwaite for independent observations. Never drop
            # singleton cells from the point estimate to manufacture an interval.
            if all(len(v) >= 2 for pair in cells for v in pair):
                terms = [(((len(a) + len(b)) / n)**2 * v.var(ddof=1) / len(v), len(v) - 1)
                         for a, b in cells for v in (a, b)]
                variance = math.fsum(term for term, _ in terms)
                if variance:
                    df = 1 / math.fsum((term / variance)**2 / df_i for term, df_i in terms)
                    margin = t.ppf(.975, df) * math.sqrt(variance)
                    low, high = adjusted - margin, adjusted + margin
        stats = (raw, pooled, adjusted, low, high)
        if spec.uptake is not None:
            # A hypothetical share of observed controls switches in each
            # supported stratum. Preserve negative gaps and exclude unknowns.
            switches = spec.uptake * sum(len(b) for _, b in cells)
            delta = spec.uptake * math.fsum(len(b) * (a.mean() - b.mean()) for a, b in cells) if n else None
            stats += (spec.uptake, switches, delta)
        if spec.diagnostics:
            # Compare reach only for the same complete eligible population with both
            # arms in every stratum. Do not regress on rounded report values.
            if n == len(frame):
                comparable.append((int(yes.sum()), adjusted))
            stats += (sum(len(b) for _, b in cells),)
            if spec.uptake is not None:
                # Stress assumption: positive contrasts disappear, negative ones persist.
                adverse = math.fsum(len(b) * min(0., a.mean() - b.mean()) for a, b in cells)
                stats += (spec.uptake * adverse if n else None,)
        rows.append((name, len(frame), len(frame) - len(x), int(yes.sum()), int(no.sum()), len(names),
                     len(cells), n, *(_rounded(v, spec.significant_digits) for v in stats)))
    columns = ["period", "eligible", "unknown", "exposed", "control", "strata", "overlap_strata", "overlap_n",
               "raw_gap", "overlap_gap", "adjusted_gap", "lower95", "upper95"]
    if spec.uptake is not None:
        columns.extend(["assumed_uptake", "scenario_switches", "scenario_total_gap"])
    if spec.diagnostics:
        columns.append("supported_controls")
        if spec.uptake is not None:
            columns.append("scenario_adverse_gap")
        # Descriptive only. Exposures may overlap, so no independent-feature p-value.
        correlation = None
        if len(comparable) >= 3:
            reach, gaps = np.asarray(comparable, dtype=float).T
            if np.ptp(reach) and np.ptp(gaps):
                correlation = _rounded(np.corrcoef(reach, gaps)[0, 1], spec.significant_digits)
        columns.extend(["reach_gap_n", "reach_gap_r"])
        rows = [(*row, len(comparable), correlation) for row in rows]
    if spec.window:
        columns.extend(["roster_n", "unknown_activity_n", "outside_n", "active_n", "unobserved_n",
                        "chronology_conflicts", "eligible_conflicts", "window_start", "window_end_exclusive"])
        rows = [(*row, *counts, spec.window.start, spec.window.end) for row in rows]
    return columns, rows


def _compute(spec, source, audit):
    import numpy as np
    import pandas as pd

    # Object dtype preserves large keys, decimals, and integer labels with NULL prediction targets.
    frame = pd.DataFrame(source.rows, columns=source.columns, dtype=object)
    audit.update(numpy=np.__version__, pandas=pd.__version__)
    if spec.method in {"group_test", "correlations", "stratified", "paired_window"}:
        import scipy
        audit["scipy"] = scipy.__version__
        if spec.method == "paired_window":
            return _paired_window(spec, frame, np)
        if spec.method == "stratified":
            return _stratified(spec, frame, np)
        return _pair_tests(spec, frame, np)
    x = _matrix(frame[spec.features], np)
    if spec.method == "describe":
        values = np.stack([x.mean(0), x.std(0, ddof=1), x.min(0), np.median(x, 0), x.max(0)], axis=1)
        if not np.isfinite(values).all():
            raise ValueError("statistics are not finite")
        return ["feature", "count", "mean", "sample_std", "min", "median", "max"], [
            (name, len(x), *row) for name, row in zip(spec.features, values.tolist())]
    import scipy
    audit["scipy"] = scipy.__version__
    if spec.method == "distribution":
        return _distribution(spec, frame, x, np)
    if spec.method == "associations":
        return _associations(spec, frame, x, np)
    if spec.method == "ols":
        return _ols(spec, frame, x, np, audit)
    if spec.method == "pearson":
        from scipy.stats import pearsonr

        r, p = pearsonr(*x.T)
        if not np.isfinite([r, p]).all():
            raise ValueError("pearson requires varying features")
        return ["count", "pearson_r", "p_value"], [(len(x), float(r), float(p))]
    import sklearn
    from sklearn.exceptions import ConvergenceWarning
    from threadpoolctl import threadpool_info

    audit["sklearn"] = sklearn.__version__
    audit["blas"] = [{k: item.get(k) for k in ("internal_api", "version", "num_threads")}
                     for item in threadpool_info() if item["user_api"] == "blas"]
    warnings.simplefilter("error", ConvergenceWarning)
    return _predict(spec, frame, x, np, audit)


def compute(raw, source):
    from .data import ReadonlyResult, _BoundedCsvBuffer

    spec = validate_science(raw)
    if len(source.rows) < 2 or source.capped or not source.csv:
        raise ValueError("science requires a complete input of at least two rows")
    for field in ("probability_for", "features", "keep", "components", "key", "target", "split", "within",
                  "cluster", "group", "day"):
        value = getattr(spec, field)
        for name in value if isinstance(value, list) else [value]:
            if name and name not in source.columns:
                hint = (" Project the desired class as a SQL column and supply its alias as a string."
                        if field == "probability_for" else " Check the projected SQL column names and aliases.")
                raise ValueError(f"science column missing from SQL result for {field}: {name!r}.{hint}")
    if len(set(source.columns)) != len(source.columns):
        raise ValueError("science needs unique SQL column names")
    if (spec.method not in {"stratified", "paired_window"} and spec.key
            and (spec.output in source.columns or len(set(spec.keep)) != len(spec.keep))):
        raise ValueError("use unique keep columns and a new prediction output name")
    audit = dict(version=1, spec=raw, effective=spec.model_dump(exclude_none=True),
                 platform=sys.platform, python=sys.version.split()[0], input_rows=len(source.rows),
                 input_sha256=hashlib.sha256(source.csv.encode()).hexdigest())
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        try:
            columns, rows = _compute(spec, source, audit)
        except ImportError:
            raise ValueError("science dependencies unavailable; install harness-science in the SQL executor") from None
        except (Warning, ArithmeticError):
            raise ValueError("science fit or statistics failed; check scales, variation and class sizes") from None
    buffer = _BoundedCsvBuffer()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    writer.writerows(rows)
    output = buffer.getvalue()
    audit["output_sha256"] = hashlib.sha256(output.encode()).hexdigest()
    return ReadonlyResult(columns, rows, len(rows), False, output), audit
