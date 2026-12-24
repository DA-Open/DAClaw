"""Offline export from a trusted product run. Never run submitted HTML or model code."""
import argparse
from base64 import b64decode
import csv
from html import unescape
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from .analysis_archive import read_archive
from .product import digest, write_json


def projection(html, entry, queries):
    tag = re.search(r'<div id="c0" class="chart"([^>]*)>', html)
    density = re.search(r'<img class="density" ([^>]*)src="data:image/png;base64,([a-zA-Z0-9+/=]+)">', html)
    tag = tag or density
    title = re.search(r'<h1>(.*?)</h1>', html, re.S)
    if not tag or not title:
        raise ValueError("missing plot")
    fields = dict(re.findall(r'data-([\w-]+)="([^"]*)"', tag[1]))
    ref = fields["query-ref"]
    if ref not in entry["query_refs"] or ref not in queries:
        raise ValueError("plot query not bound to verified delivery")
    query = queries[ref]
    if digest(query["csv"].encode()) != query["csv_sha256"]:
        raise ValueError("CSV digest mismatch")
    columns = [int(i) for i in fields["source-columns"].split(",")]
    rows = list(csv.reader(StringIO(query["csv"], newline=""), strict=True))
    if (len(rows) != query["rows"] + 1 or query["rows"] != int(fields["rows"])
            or not rows or not columns or len(set(columns)) != len(columns)
            or min(columns) < 0 or max(columns) >= len(rows[0])
            or any(len(row) != len(rows[0]) for row in rows)):
        raise ValueError("incomplete chart projection")
    if density and fields["chart-type"] == "hexbin":
        # Binning and transforms operate on source rows. Preserve the full
        # filtered table, including fields not used as coordinates.
        return {"png": b64decode(density[2], validate=True)}, query["csv"], ref
    data = StringIO(newline="")
    writer = csv.writer(data, lineterminator="\n")
    writer.writerows([row[i] for i in columns] for row in rows)
    raw = html.split("var ch = echarts.init(document.getElementById('c0'));", 1)[-1].strip()
    if not raw.startswith("ch.setOption("):
        raise ValueError("unknown renderer")
    option, end = json.JSONDecoder().raw_decode(raw, len("ch.setOption("))
    if not raw.startswith(");", end) or not isinstance(option, dict):
        raise ValueError("expected inert chart data")
    plot = {"title": unescape(title[1]), "option": option}
    subtitle = re.search(r'<p class="muted">(.*?)</p>', html, re.S)
    if subtitle:
        plot["subtitle"] = unescape(subtitle[1])
    return plot, data.getvalue(), ref


def rasterize(plot, dest):
    if "png" in plot:
        from PIL import Image
        from io import BytesIO
        with Image.open(BytesIO(plot["png"])) as image:
            if image.format != "PNG" or image.width * image.height > 16_000_000:
                raise ValueError("invalid density image")
            image.verify()
            stats = dict(width=image.width, height=image.height, renderer="hexbin")
        dest.write_bytes(plot["png"])
        return stats
    from agent.data_agent.viz import _ECHARTS_PATH

    env = {key: os.environ[key] for key in ("PATH", "USERPROFILE", "LOCALAPPDATA", "TEMP", "TMP",
                                            "SYSTEMROOT", "HOME", "NODE_PATH", "DARA_CHROMIUM", "PLAYWRIGHT_BROWSERS_PATH")
           if key in os.environ}
    proc = subprocess.run(["node", str(Path(__file__).with_name("render_verified.cjs")),
                           str(_ECHARTS_PATH.resolve(strict=True)), str(dest.resolve())],
                          env=env, input=json.dumps(plot, allow_nan=False).encode(),
                          stdout=subprocess.PIPE, timeout=60, check=True)
    return json.loads(proc.stdout)


def localize_tables(report, queries, stage, *, attachments=None):
    tables = {}
    for key, row in queries.items():
        for ref in (key, row["csv_ref"]):
            if ref in tables and tables[ref] is not row:
                raise ValueError("ambiguous table reference")
            tables[ref] = row
    names = {}

    def bind(match):
        ref = match[1]
        if attachments and ref in attachments:
            return attachments[ref]
        query = tables.get(ref)
        if query is None or digest(query["csv"].encode()) != query["csv_sha256"]:
            raise ValueError("report links an unverified table")
        # A query receipt and its result CSV point to one sealed table.
        ref = query["csv_ref"]
        if ref not in names:
            names[ref] = f"table_{len(names) + 1:02}.csv"
            (stage / names[ref]).write_bytes(query["csv"].encode())
        return names[ref]

    return re.sub(r"(?<=\]\()artifact:(?://)?(art_[a-f0-9]{32})(?=\))", bind, report)


def short_query_refs(report, queries):
    """Only relabel verified query IDs in the reader copy. Keep the archive intact."""
    labels = {ref: f"Q{i:02}" for i, ref in enumerate(queries, 1)}

    def label(match):
        return labels.get(match[0], match[0])

    return re.sub(r"(?<![\w/:.-])art_[a-f0-9]{32}(?![\w/-])", label, report), labels


def _query_event(label, row):
    """Preserve the executed transform when SQL alone only describes its inputs."""
    event = f"{label} {row['query_ref']}\n{row['sql']}"
    if "science" in row:
        audit = row["science"]
        if audit.get("output_sha256") != row["csv_sha256"] or digest(row["csv"].encode()) != row["csv_sha256"]:
            raise ValueError("science result digest mismatch")
        # Include the declared calculation, never raw training rows or runtime details.
        spec = json.dumps(audit["spec"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        event += f"\ndata.query science={spec}"
        if audit["spec"].get("method") == "ols":
            # A bounded coefficient table is aggregate evidence, not row-level predictions.
            event += f"\n{audit['covariance']} SE, t df={audit['reference_df']}\n{row['csv']}"
        elif audit["spec"].get("method") in {"group_test", "correlations"}:
            event += f"\nPairwise tests (Holm within method)\n{row['csv']}"
        elif audit["spec"].get("method") == "associations":
            event += f"\nMarginal Pearson and group means (x <= low_max, middle, x >= high_min)\n{row['csv']}"
    return event


def _attachment(source, entry):
    ref = entry["ref"]
    if (entry["kind"] not in ("chart", "report") or entry["status"] != "archived" or not re.fullmatch(r"art_[a-f0-9]{32}", ref)
            or entry["file"] != f"{entry['kind']}-{ref}.html"):
        raise ValueError("attachment unavailable for verified export")
    path = source / entry["file"]
    if path.is_symlink() or digest(body := path.read_bytes()) != entry["sha256"]:
        raise ValueError("attachment content mismatch")
    return body


def export(run, *, model_dir=None):
    result = json.loads((run / "run.json").read_bytes())
    visual = result["suite"] == "dv-world"
    uid = result["case_id"]
    if not re.fullmatch(r"dv-evol-\d+" if visual else r"dacomp-\d+", uid):
        raise ValueError("invalid task")
    source = run / "product"
    queries = {q["query_ref"]: q for q in read_archive(source, result)}
    entries = result["receipt"].get("attachments", [])
    charts = [a for a in entries if a["kind"] == "chart"]
    if visual and len(charts) != 1:
        raise ValueError("expected one unambiguous figure")
    model_dir = run / "submission" if model_dir is None else model_dir
    model_dir.mkdir(parents=True, exist_ok=True)
    dest = model_dir / uid
    manifest = model_dir / (uid + ".receipt.json")
    if dest.exists() or manifest.exists():
        raise FileExistsError(dest)
    with TemporaryDirectory(dir=model_dir) as tmp:
        stage = Path(tmp) / uid
        stage.mkdir()
        report = re.sub(r"<!-- da-ref: .*? -->", "", (source / "report.md").read_text(encoding="utf-8"))
        figures = []
        attachments = {}
        labels = {}
        for i, entry in enumerate(charts, 1):
            plot, table, ref = projection(_attachment(source, entry).decode(), entry, queries)
            if not visual:
                from agent.data_agent.viz import _PAGE_CSS

                plot["pageCSS"] = _PAGE_CSS
            filename = "result.png" if visual else f"figure_{i:02}.png"
            stats = rasterize(plot, stage / filename)
            figures.append(dict(stats, query_ref=ref, file=filename, html_sha256=entry["sha256"]))
            if visual:
                (stage / "result.csv").write_bytes(table.encode())
            else:
                attachments[entry["ref"]] = filename
        if not visual:
            links = set(re.findall(r"\]\(artifact:(?://)?(art_[a-f0-9]{32})\)", report))
            reports = (a for a in entries if a["kind"] == "report" and a["ref"] in links)
            for i, entry in enumerate(reports, 1):
                from harness.personal.web_page import _snapshot

                body = _attachment(source, entry)
                if not set(entry["query_refs"]).issubset(queries):
                    raise ValueError("report source not bound to verified delivery")
                # Keep the supplementary text without executing or shipping archived scripts.
                filename = f"report_{i:02}.txt"
                (stage / filename).write_text(_snapshot(body, "text/html", "utf-8", "").text, encoding="utf-8")
                attachments[entry["ref"]] = filename
            report = localize_tables(report, queries, stage, attachments=attachments)
            report, labels = short_query_refs(report, queries)
            for i, figure in enumerate(figures, 1):
                filename = figure["file"]
                if not re.search(r"!\[[^\]\n]*\]\(" + re.escape(filename) + r"\)", report):
                    report += f"\n\n![Figure {i}]({filename})\n"
            (stage / f"{uid}.md").write_text(report, encoding="utf-8")
            events = [f"{step['seq']} {step.get('tool', step['type'])} {step.get('status', '')}"
                      for step in result["tasks"][-1]["steps"]]
            events += [_query_event(labels[ref], q) for ref, q in queries.items()]
            events.append("Delivered answer\n" + report)
            (stage / f"{uid}-traj.txt").write_text("\n".join(events), encoding="utf-8")
        files = {p.name: digest(p.read_bytes()) for p in stage.iterdir()}
        stage.rename(dest)
    write_json(manifest, dict(case_id=uid, files=files, figures=figures, query_labels=labels,
                              run_sha256=digest((run / "run.json").read_bytes())))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--model-dir", type=Path, help="Write a case directory for the upstream evaluator.")
    args = parser.parse_args()
    export(args.run, model_dir=args.model_dir)
