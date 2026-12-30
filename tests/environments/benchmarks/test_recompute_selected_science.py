"""Independent, synthetic check of what the private query receipts can establish."""
import csv
import io
import re
from statistics import mean

import numpy as np
import pytest

from harness.contracts import canonical_hash
from harness.runtime.models import result_step, tool_step
from environments.benchmarks.harness_product import product
from environments.benchmarks.harness_product.analysis_archive import read_archive
from environments.benchmarks.harness_product.inputs import Case


# Rows have unequal weights. Neither customer frequency nor the row key defines a fold.
DATA = b"""rid,customer,x,y,w
1,10,1,4,1
2,11,9,17,2
3,12,6,16,5
4,11,5,9,1
5,10,8,15,2
6,13,4,8,3
7,12,2,6,1
8,13,8,21,1
"""
CLUSTER = """WITH grouped AS (
 SELECT customer, sum(w*x)/sum(w) AS center FROM events GROUP BY customer
) SELECT customer, center, CASE WHEN abs(center-2)<=abs(center-9) THEN 2 ELSE 9 END AS prototype
FROM grouped ORDER BY customer"""
SPLIT = """SELECT *, CASE WHEN customer%2={} THEN 'predict' ELSE 'train' END AS part
FROM events ORDER BY rid"""
SPEC = dict(method="linear_regression", features=["x"], key="rid", target="y", split="part",
            keep=["rid", "customer", "x", "y", "w"], seed=37)


def _steps(case, path):
    def references(context):
        return re.findall(r"^query_ref: (\S+)", product.demo.tool_text(context), re.M)

    def draft(context):
        refs = references(context)
        assert len(refs) == 4, product.demo.tool_text(context)[-1200:]
        markdown = (f"## Question\n{case.question}\n\n## Answer\n"
                    "Evidence includes assignments, customer folds and a random row control.\n\n## Evidence\n- "
                    + "\n- ".join(refs))
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": markdown}))

    def submit(context):
        artifact = re.findall(r"wrote artifact.+? as (art_\w+)", product.demo.tool_text(context))[-1]
        return result_step("Analysis completed.", {"analysis": artifact}, references(context))

    control = {k: v for k, v in SPEC.items() if k != "split"}
    control["test_size"] = 0.5
    return [tool_step(("data.connect", {"path": path, "name": "events"})),
            tool_step(("data.query", {"sql": CLUSTER}),
                      ("data.query", {"sql": "SELECT * FROM events ORDER BY rid", "science": control}),
                      *(("data.query", {"sql": SPLIT.format(i), "science": SPEC}) for i in range(2))),
            draft, submit]


def _recompute(queries):
    # Rebuild ordered model inputs independently from authorized source bytes.
    rows = [[int(x) for x in row] for row in list(csv.reader(io.StringIO(DATA.decode())))[1:]]
    groups = {c: [r for r in rows if r[1] == c] for c in {r[1] for r in rows}}
    clusters, = [q for q in queries if "science" not in q]
    assert clusters["sql"] == CLUSTER
    assignments = {}
    for row in csv.DictReader(io.StringIO(clusters["csv"])):
        customer = int(row["customer"])
        assert customer not in assignments
        group = groups[customer]
        center = sum(r[2]*r[4] for r in group) / sum(r[4] for r in group)
        assert float(row["center"]) == pytest.approx(center)
        assignments[customer] = min([2, 9], key=lambda p: abs(p-center))
        assert int(row["prototype"]) == assignments[customer]
    assert assignments.keys() == groups.keys()
    seen = set()
    losses = [0., 0.]
    for q in queries:
        assert q["source_sha256"] == [product.digest(DATA)]
        assert q["csv_sha256"] == product.digest(q["csv"].encode())
        if "science" not in q:
            continue
        audit = q["science"]
        assert audit["effective"]["seed"] == 37
        assert audit["effective"]["score_all"] is False and not audit["includes_training"]
        assert audit["output_sha256"] == q["csv_sha256"]
        scored = list(csv.DictReader(io.StringIO(q["csv"])))
        keys = [int(p["rid"]) for p in scored]
        train = [r for r in rows if r[0] not in keys]
        held = [r for r in rows if r[0] in keys]
        assert {r[1] for r in train}.isdisjoint(r[1] for r in held), "customer leakage"
        assert audit["spec"] == SPEC
        assert keys == [r[0] for r in held] and seen.isdisjoint(keys), "duplicate or unknown key"
        seen.update(keys)
        assert q["sql"] == SPLIT.format(held[0][1] % 2)
        assert audit["train_key_hash"] == canonical_hash([str(r[0]) for r in train])
        assert audit["scored_key_hash"] == canonical_hash(list(map(str, keys)))
        inputs = io.StringIO()
        writer = csv.writer(inputs, lineterminator="\n")
        writer.writerow([*SPEC["keep"], "part"])
        writer.writerows([*r, "predict" if r in held else "train"] for r in rows)
        assert audit["input_sha256"] == product.digest(inputs.getvalue().encode())
        # Closed-form OLS and constant training mean. Both evaluated on the
        # same rows with the same observation weights and global denominator.
        mx, my = (mean(r[i] for r in train) for i in (2, 3))
        slope = sum((r[2]-mx)*(r[3]-my) for r in train) / sum((r[2]-mx)**2 for r in train)
        for row, actual in zip(held, scored, strict=True):
            assert [int(actual[k]) for k in SPEC["keep"]] == row
            predicted = my + slope*(row[2]-mx)
            assert float(actual["prediction"]) == pytest.approx(predicted)
            for i, estimate in enumerate((my, predicted)):
                losses[i] += row[4]*abs(row[3]-estimate)
    assert seen == {r[0] for r in rows}, "incomplete coverage"
    return assignments, [v/sum(r[4] for r in rows) for v in losses]


@pytest.mark.asyncio
async def test_grouped_predictions(tmp_path, monkeypatch):
    question = "Group customers by nearest prototype and compare customer folds with a random row split."
    case = Case("dacomp-da", "local-folds", question, data=(("events.csv", DATA),))
    monkeypatch.setattr(product.demo, "analysis_steps", _steps)
    out = tmp_path / "product"
    result = await product.run_case(case, out, max_calls=6, retries=0, url=None, model_name="offline", token_budget=96000)
    assert result["status"] == "delivered", (result.get("runner_error"), result["tasks"][-1]["verification"])
    records = read_archive(out, result)
    assert result["receipt"]["analysis_evidence"]["science_receipts"] == 3
    control, = [q for q in records if "test_size" in q.get("science", {}).get("spec", {})]
    permutation = np.random.RandomState(37).permutation(8) + 1
    assert control["science"]["train_key_hash"] == canonical_hash(list(map(str, permutation[4:])))
    assert control["science"]["scored_key_hash"] == canonical_hash(list(map(str, sorted(permutation[:4]))))
    queries = [q for q in records if q is not control]
    assert len(queries) == 3
    print("assignments and weighted MAE (baseline, model)", _recompute(queries))
    fold = next(q for q in queries if "science" in q)
    with pytest.raises(AssertionError, match="duplicate"):
        _recompute([*queries, fold])
    with pytest.raises(AssertionError, match="incomplete"):
        _recompute([q for q in queries if q is not fold])
    with pytest.raises(AssertionError, match="customer leakage"):
        _recompute([*queries, control])
