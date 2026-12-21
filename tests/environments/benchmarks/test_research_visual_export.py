"""Research export must preserve verified query identity, order and byte-level provenance."""
from hashlib import sha256

import pytest

from environments.benchmarks.harness_product.research_analysis import public_dv
from environments.benchmarks.harness_product.visual_export import localize_tables, projection


def test_column_totals_do_not_prove_row_alignment(tmp_path):
    from environments.benchmarks.harness_product.extended_data_grader import row_diagnostics

    gold, trial = tmp_path / "gold.csv", tmp_path / "plot.csv"
    gold.write_text("key,n\nA,1\nB,2\n", encoding="utf8")
    for text, matched in [("n,key\n2,B\n1,A\n", 2), ("key,n\nA,2\nB,1\n", 0), ("n\n1\n2\n", None)]:
        trial.write_text(text, encoding="utf8")
        info = row_diagnostics(gold, trial, str)
        assert info["matched_rows"] == matched
        assert info["all_rows_match"] == (matched == 2)


def test_localize_only_digest_bound_links(tmp_path):
    ref = "art_" + "a" * 32
    data = "label,measure\na,3\n"
    q = dict(csv_ref=ref, csv=data, csv_sha256=sha256(data.encode()).hexdigest())
    report = f"[rows](artifact:{ref})"
    assert localize_tables(report, {"q": q}, tmp_path) == "[rows](table_01.csv)"
    assert (tmp_path / "table_01.csv").read_bytes() == data.encode()
    with pytest.raises(ValueError, match="unverified"):
        localize_tables(report, {}, tmp_path)
    with pytest.raises(ValueError, match="unverified"):
        localize_tables(report, {"q": dict(q, csv="other")}, tmp_path)


@pytest.mark.parametrize("prefix", ["artifact:", "artifact://"])
def test_verified_attachments_are_not_treated_as_tables(tmp_path, monkeypatch, prefix):
    from environments.benchmarks.harness_product import visual_export as ve
    import json

    source = tmp_path / "product"
    source.mkdir()
    chart, report = "art_" + "b" * 32, "art_" + "c" * 32
    entries = []
    for kind, ref, body in [
        ("chart", chart, b"<h1>Example</h1>"),
        ("report", report, b"<p>Details</p><script>untrusted()</script>"),
    ]:
        file = f"{kind}-{ref}.html"
        (source / file).write_bytes(body)
        entries.append(dict(kind=kind, ref=ref, status="archived", file=file, query_refs=["q"],
                            sha256=sha256(body).hexdigest()))
    (source / "report.md").write_text(f"![Graph]({prefix}{chart}) [Details]({prefix}{report})")
    result = dict(suite="dacomp-da", case_id="dacomp-001", tasks=[{"steps": []}], receipt={"attachments": entries})
    (tmp_path / "run.json").write_text(json.dumps(result))
    monkeypatch.setattr(ve, "read_archive", lambda *_: [{"query_ref": "q", "csv_ref": "art_" + "a" * 32, "sql": "SELECT 1"}])
    monkeypatch.setattr(ve, "projection", lambda *_: ({}, "", "q"))

    def draw(plot, path):
        assert ".wrap" in plot["pageCSS"]
        path.write_bytes(b"figure")
        return {}

    monkeypatch.setattr(ve, "rasterize", draw)
    ve.export(tmp_path)
    output = tmp_path / "submission" / result["case_id"]
    assert (output / "dacomp-001.md").read_text() == "![Graph](figure_01.png) [Details](report_01.txt)"
    assert (output / "report_01.txt").read_text() == "Details"
    (source / entries[0]["file"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="mismatch"):
        ve.export(tmp_path, model_dir=tmp_path / "changed")
    with pytest.raises(ValueError, match="unverified"):
        localize_tables(f"[unknown]({prefix}{chart})", {}, tmp_path)


def test_only_packaged_public_inputs(tmp_path):
    task = tmp_path / "dv-world/hf/DV-Evol/tasks/dv-evol-999"
    task.mkdir(parents=True)
    for name in ("task.md", "data_new.csv", "fig.png", "gold.csv", "plot_gold.py"):
        (task / name).write_text(name, encoding="utf8")
    assert public_dv(tmp_path, task.name) == ("task.md", b"data_new.csv", b"fig.png")
    for invalid in ("../gold", "dv-evol-999/../gold", "dv-evol-999/"):
        with pytest.raises(ValueError):
            public_dv(tmp_path, invalid)


def test_verified_plot_only_reads_authorized_columns_in_order():
    html = ('<h1>A &amp; B</h1><div id="c0" class="chart" data-query-ref="q" '
            'data-rows="2" data-source-columns="2,0"></div>'
            "var ch = echarts.init(document.getElementById('c0'));"
            'ch.setOption({"series":[]});')
    csv = 'y,internal,x\n5,x,"foo,bar"\n8,y,bar\n'
    queries = {"q": dict(csv=csv, csv_sha256=sha256(csv.encode()).hexdigest(), rows=2)}
    args = ({"query_refs": ["q"]}, queries)
    plot, data, ref = projection(html, *args)
    assert ref == "q" and plot == {"title": "A & B", "option": {"series": []}}
    assert data == 'x,y\n"foo,bar",5\nbar,8\n'
    labelled = html.replace("</h1>", '</h1><p class="muted">X &amp; Y</p>')
    assert projection(labelled, *args)[0]["subtitle"] == "X & Y"
    for old, new in [('ref="q"', 'ref="unknown"'), ('2,0', '-1,0'), ('rows="2"', 'rows="1"'),
                     ('2,0', '0,0'), ('2,0', '3,0'), ('{"series":[]}', 'run()')]:
        with pytest.raises(ValueError):
            projection(html.replace(old, new), *args)
    queries["q"]["csv"] = csv + "1,2,3\n"
    with pytest.raises(ValueError, match="digest mismatch"):
        projection(html, *args)


def test_trajectory_keeps_the_verified_transform_without_exporting_training_data():
    from environments.benchmarks.harness_product.visual_export import _query_event

    row = {"query_ref": "q", "sql": "SELECT x, y FROM points", "csv": "period,coefficient\nx,3\n"}
    event = _query_event("Q01", row)
    assert event == "Q01 q\nSELECT x, y FROM points"
    row["csv_sha256"] = sha256(row["csv"].encode()).hexdigest()
    row["science"] = {"spec": {"method": "ols", "target": "y", "features": ["x"]},
                      "output_sha256": row["csv_sha256"], "platform": "private", "covariance": "HC1",
                      "reference_df": 8}
    spec = 'science={"features":["x"],"method":"ols","target":"y"}'
    assert _query_event("Q01", row) == event + f"\ndata.query {spec}\nHC1 SE, t df=8\n" + row["csv"]
    with pytest.raises(ValueError, match="science result digest mismatch"):
        _query_event("Q01", dict(row, csv="different"))
    row["science"]["output_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="science result digest mismatch"):
        _query_event("Q01", row)


def test_association_trace_keeps_only_verified_aggregate_results():
    from environments.benchmarks.harness_product.visual_export import _query_event

    csv = "period,pearson_r,low_mean,mid_mean,high_mean\nx,0,1,7,1\n"
    digest = sha256(csv.encode()).hexdigest()
    row = dict(query_ref="q", sql="SELECT x,y FROM points", csv=csv, csv_sha256=digest,
               science={"spec": {"method": "associations", "features": ["x"], "target": "y"},
                        "output_sha256": digest})
    assert _query_event("Q01", row).endswith(csv)
    with pytest.raises(ValueError, match="digest mismatch"):
        _query_event("Q01", dict(row, csv=csv + "y,0,0,0,0\n"))
    for method in ("group_test", "correlations"):
        row["science"]["spec"]["method"] = method
        assert _query_event("Q01", row).endswith(csv)
    row["science"]["spec"]["method"] = "linear_regression"
    assert csv not in _query_event("Q01", row)
