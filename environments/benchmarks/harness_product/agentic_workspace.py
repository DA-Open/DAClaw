"""Full-domain AgenticDataBench sample. No task-specific file selection reaches Dara."""
import argparse
import asyncio
import base64
from contextlib import AsyncExitStack
import csv
from hashlib import sha1
from io import BytesIO
import json
import os
from pathlib import Path
import re
import struct
from tempfile import TemporaryDirectory
import time
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import duckdb

from harness.contracts import Limits, RunLane, ToolResult, ToolStatus
from harness.results.checkers.analysis_evidence import CsvOutputSchema
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.tools.connectors.data import INLINE_CHARS

from . import agentic_dev, data_delivery, paper_deepseek, product
from .inputs import Case, required_text
from .product import digest, write_json
from .session import product_session

TREES = {
    "agriculture": ("34052f4bed828e9068a8baa4805fe13ba2788dac3264e6d833703ef825f9c5b9", 14),
    "healthcare": ("e2d6937c3949490e6ea7473781609c2d977036e20b4656e4ddcba3b6b8974e27", 15),
    "tourism": ("49f3dac74fa16a0b57396a9aedeee2a7d4fc0629b9371d1bb22a01ec97bbc1e5", 18),
}
LIMITS = Limits(max_model_calls=20, max_tool_calls=24, max_total_tokens=240000, timeout_sec=600)
BLOCKED = (*agentic_dev.CASES, "data_sources", "gold_file_name", "eval_func", "compare_csv(", "result.csv")


def full_case(source, bank, bundle, uid):
    row = agentic_dev.task_definition(source, uid)
    domain = row["domain"]
    pin, count = TREES[domain]
    tree = (bundle / agentic_dev.SUITE / f"{domain}-tree.json").read_bytes()
    manifest = json.loads((bank / agentic_dev.SUITE / "hf.json").read_bytes())
    prefix = f"datasets/{domain}/"
    expected = {v["rfilename"].removeprefix(prefix) for v in manifest["siblings"]
                if v["rfilename"].startswith(prefix)}
    if digest(tree) != pin or manifest["sha"] != agentic_dev.DATA_REV:
        raise ValueError("unexpected HF source tree")
    files = {}
    for item in json.loads(tree):
        if item["type"] != "file":
            continue
        name = Path(item["path"]).relative_to(prefix).as_posix()
        path = bundle / domain / name
        if path.is_symlink() or not path.resolve().is_relative_to((bundle / domain).resolve()):
            raise ValueError("unexpected public source path")
        body = path.read_bytes()
        if "lfs" in item:
            valid = digest(body) == item["lfs"]["oid"]
        else:
            valid = sha1(f"blob {len(body)}\0".encode() + body).hexdigest() == item["oid"]
        if len(body) != item["size"] or not valid:
            raise ValueError(f"wrong public source {name}")
        files[name] = body
    if len(files) != count or set(files) != expected or not set(row["data_sources"]).issubset(files):
        raise ValueError("incomplete domain")
    # Every path is already provided through the normal task input references.
    prompt = required_text(row["question"], "question")
    if any(label in prompt or any(label in name for name in files) for label in BLOCKED):
        raise ValueError("private task metadata")
    return Case("dacomp-da", uid, prompt, data=tuple(sorted(files.items())), export_csv=True), row


class DocumentReader:
    """After gateway authorization, page this exact DOCX without pushing binary data into text previews."""

    def __init__(self, original, path):
        self.original, self.spec, self.path = original, original.spec, path
        self.sha = digest(path.read_bytes())
        self.lines, self.images = [], {}
        with ZipFile(BytesIO(path.read_bytes())) as package:
            for part in ("word/document.xml", "word/footnotes.xml"):
                doc = ET.fromstring(package.read(part))
                for para in doc.findall(".//{*}p"):
                    self.lines.append("".join(node.text or "" for node in para.findall(".//{*}t")))
            for n, name in enumerate(sorted(x for x in package.namelist() if x.startswith("word/media/")), 1):
                binary = package.read(name)
                encoded = base64.b64encode(binary).decode("ascii")
                pages = [encoded[k:k + 1024] for k in range(0, len(encoded), 1024)]
                if base64.b64decode("".join(pages), validate=True) != binary:
                    raise ValueError("media extraction failed")
                offset = n * 10000
                self.images[offset] = (name, digest(binary), pages)
                self.lines.append(f"{name}: Base64 (no visual interpretation), offset={offset}, "
                                  f"{len(pages)} lines. Use files.read with this offset and limit <= 4.")

    async def execute(self, call):
        if Path(call.args["path"]).resolve() != self.path:
            return await self.original.execute(call)
        if digest(self.path.read_bytes()) != self.sha:
            raise ValueError("changed input")
        offset = call.args.get("offset", 1)
        limit = min(call.args.get("limit", 400), 2000)
        base, lines, label = 1, self.lines, self.path.name
        for start, (name, _, encoded) in self.images.items():
            if start <= offset < start + len(encoded):
                base, lines, label, limit = start, encoded, name, min(limit, 4)
                break
        page = lines[offset - base:offset - base + limit]
        header = f"{label}: lines {offset}-{offset + len(page) - 1}, last={base + len(lines) - 1}"
        return ToolResult(status=ToolStatus.SUCCEEDED, summary=header + "\n" + "\n".join(page),
                          data={"lines": len(lines), "sha256": self.sha})


def _geo_lines(path):
    """Lossless coordinate and field views for the pinned polygon archive."""
    data = path.read_bytes()
    if path.suffix == ".dbf":
        count, header, stride = struct.unpack_from("<IHH", data, 4)
        fields = [(data[i:i+11].rstrip(b"\0").decode("ascii"), data[i+16]) for i in range(32, header-1, 32)]
        if sum(width for _, width in fields) + 1 != stride or header + count * stride + 1 != len(data):
            raise ValueError("unexpected DBF record size")
        yield json.dumps([name for name, _ in fields])
        for i in range(count):
            start, cells = header + i * stride, []
            if data[start] != 32:
                raise ValueError("unexpected deleted DBF record")
            start += 1
            for _, width in fields:
                cells.append(data[start:start+width].decode("utf8").strip())
                start += width
            yield json.dumps(cells, ensure_ascii=False)
        return
    if struct.unpack_from("<ii", data, 28) != (1000, 5) or struct.unpack_from(">i", data, 24)[0] * 2 != len(data):
        raise ValueError("expected the original polygon shapefile")
    yield f"Polygon extent {struct.unpack_from('<dddd', data, 36)}"
    if path.suffix == ".shx":
        for i, (start, size) in enumerate(struct.iter_unpack(">ii", data[100:]), 1):
            yield f"record={i} byte_offset={2 * start} payload_bytes={2 * size}"
        return
    i = 100
    while i < len(data):
        num, size = struct.unpack_from(">ii", data, i)
        i += 8
        parts, length = struct.unpack_from("<ii", data, i + 36)
        if struct.unpack_from("<i", data, i)[0] != 5 or size * 2 != 44 + parts * 4 + length * 16:
            raise ValueError("invalid polygon")
        offsets = struct.unpack_from(f"<{parts}i", data, i + 44) + (length,)
        for part, (start, end) in enumerate(zip(offsets, offsets[1:]), 1):
            for j in range(start, end, 32):
                xy = [struct.unpack_from("<dd", data, i + 44 + parts * 4 + k * 16)
                      for k in range(j, min(end, j + 32))]
                yield f"record={num} part={part} point={j + 1} " + json.dumps(xy)
        i += 2 * size


def _workbook_lines(path):
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=False)
    try:
        index = 2
        directory = []
        for sheet in book:
            directory.append({"sheet": sheet.title, "offset": index, "rows": sheet.max_row,
                              "columns": sheet.max_column})
            index += sheet.max_row
        yield json.dumps(directory)
        for sheet in book:
            for n, row in enumerate(sheet.iter_rows(values_only=True), 1):
                yield json.dumps([sheet.title, n, *row], ensure_ascii=False, default=str)
    finally:
        book.close()


class PagedSources:
    """Suite-local text views. Only handle pinned files after the normal tool authorization."""
    def __init__(self, original, paths):
        self.original, self.spec = original, original.spec
        self.lines, self.wide, self.metadata = {}, {}, {}
        for path in paths:
            if path.suffix in (".shp", ".shx", ".dbf"):
                self.lines[path] = list(_geo_lines(path))
            elif path.suffix == ".xlsx":
                self.lines[path] = list(_workbook_lines(path))
            elif path.suffix == ".csv":
                with path.open("rb") as stream:
                    if len(stream.readline()) < 65536:
                        continue
                    stream.seek(0)
                    offsets, width = [], 0
                    while raw := stream.readline():
                        row, = csv.reader([raw.decode("utf-8-sig")], strict=True)
                        if width and len(row) != width:
                            raise ValueError("inconsistent width in wide CSV")
                        width = len(row)
                        offsets.append(stream.tell() - len(raw))
                self.wide[path] = offsets, width, (width + 63) // 64
            else:
                continue
            if path in self.lines:
                self.metadata[path] = {"lines": len(self.lines[path]), "sha256": digest(path.read_bytes())}
            else:
                offsets, width, stride = self.wide[path]
                self.metadata[path] = {"lines": len(offsets) * stride, "rows_including_header": len(offsets),
                                       "columns": width, "pages_per_row": stride, "sha256": digest(path.read_bytes())}

    def page(self, path, index):
        if path not in self.wide:
            return self.lines[path][index]
        offsets, width, stride = self.wide[path]
        row, part = divmod(index, stride)
        with path.open("rb") as source:
            source.seek(offsets[row])
            cells, = csv.reader([source.readline().decode("utf-8-sig")], strict=True)
        start = 64 * part
        return (f"row={row + 1} (header=1) columns={start + 1}-{min(start + 64, width)} of {width}; "
                f"{stride} pages per row. " + json.dumps(cells[start:start+64], ensure_ascii=False))

    async def execute(self, call):
        path = Path(call.args["path"]).resolve()
        if path not in self.metadata:
            return await self.original.execute(call)
        meta = self.metadata[path]
        if digest(path.read_bytes()) != meta["sha256"]:
            raise ValueError("changed input")
        offset = call.args.get("offset", 1)
        pages = []
        for i in range(offset - 1, min(meta["lines"], offset - 1 + call.args.get("limit", 400))):
            entry = self.page(path, i)
            if pages and sum(map(len, pages)) + len(entry) > 4200:
                break
            pages.append(entry)
        end = offset + len(pages) - 1
        head = f"{path.name}: pages {offset}-{end} of {meta['lines']}"
        if end < meta["lines"]:
            head += f", next offset={end + 1}"
        return ToolResult(status=ToolStatus.SUCCEEDED, summary=head + "\n" + "\n".join(pages), data=meta)


class CsvReview:
    """Review the solver's actual export without changing SQL, rows, or receipt IDs."""

    def __init__(self, connector, goal):
        self.connector = connector
        self.audit = []
        self.seeded = bool(re.search(r"\b(?:random[\s_-]+(?:state|seed)|hold[\s_-]*out)\b", goal, re.I))
        self.spec = connector.spec

    async def execute(self, call):
        result = await self.connector.execute(call)
        if result.status != ToolStatus.SUCCEEDED:
            return result
        if not call.args.get("full_csv"):
            return result
        sql = call.args["sql"]
        raw = sql.encode()
        # Ignore strings and comments, including those with non-ASCII text. Never evaluate SQL again.
        tokens = duckdb.tokenize(sql)
        names = {raw[start:end].strip().lower() for (start, token), (end, _) in zip(tokens, tokens[1:])
                 if token.name == "identifier" and raw[end:end+1] == b"("}
        profile = (result.data or {}).get("data_quality", {})
        checks = {}
        if profile.get("union"):
            checks["row_identity"] = "Check source row identity as well as counts before reporting a lossless stack."
        zero_only = any(col.get("zero") and not col.get("null") and not col.get("blank")
                        for col in profile.get("columns", []))
        if names & {b"least", b"greatest"} and zero_only and profile.get("scope") == "complete_result":
            checks["null_clamp"] = (
                "The export contains columns with zeros and no blanks or NULLs. Check whether clamping "
                "replaced missing inputs before claiming they remain missing.")
        if b"hash" in names and self.seeded:
            checks["hash_seed"] = "Check whether hashing approximated a specified random split. State any difference."
        if self.seeded and b"row_number" in names and profile.get("modulo_comparison"):
            checks["modulo_review"] = (
                "SQL contains row_number and a modulo comparison. If used for splitting, check randomness and seed.")
        clauses = profile.get("sample_clauses")
        if self.seeded and clauses and any(item["seed"] is None for item in clauses):
            checks["sample_seed"] = "A SAMPLE clause has no recorded seed. Check its role in the split."
        note = "\nExport review: " + " ".join(checks.values())
        shown = bool(checks) and len(result.summary) + len(note) <= INLINE_CHARS
        self.audit.append(dict(sql_sha256=digest(raw), flags=list(checks), shown=shown,
                               artifacts=result.artifact_refs))
        if clauses:
            self.audit[-1]["sample_clauses"] = clauses
        return result.model_copy(update={"summary": result.summary + note}) if shown else result


def offline_model(paths, reader, goal):
    """A labelled negative control exercises a real query/receipt, never a model answer."""
    ops, views = [], []
    for i, path in enumerate(paths):
        if path in reader.metadata or path.suffix not in (".csv", ".xlsx", ".sqlite"):
            ops.append(("files.read", {"path": str(path), "limit": 2}))
            if path.suffix == ".docx":
                ops.append(("files.read", {"path": str(path), "offset": 10000, "limit": 1}))
            elif path in reader.metadata:
                ops.append(("files.read", {"path": str(path), "offset": reader.metadata[path]["lines"], "limit": 1}))
            continue
        views.append(f"input_{i}")
        ops.append(("data.connect", {"path": str(path), "name": views[-1]}))
    schema = CsvOutputSchema.from_goal(goal)
    columns = schema.columns if schema else ["source_row_count"]
    totals = " UNION ALL ".join(f"SELECT count(*) AS n FROM {view}" for view in views)
    selection = ", ".join('n AS "' + name.replace('"', '""') + '"' for name in columns)
    sql = f"SELECT {selection} FROM ({totals}) probe"

    def refs(context):
        return [line.removeprefix("query_ref: ").strip() for message in context.messages
                if message["role"] == "tool" for line in message.get("content", "").splitlines()
                if line.startswith("query_ref: ")]

    def write(context):
        evidence = refs(context)
        if not evidence:
            return result_step("Offline query failed.")
        body = ("## Question\nOffline input audit\n## Answer\n"
                "The attached file contains source counts only. This is an offline negative control.\n"
                "## Evidence\n" + evidence[-1] + "\n" + chr(96) * 3 + "sql\n" + sql + "\n" + chr(96) * 3)
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": body}))

    def submit(context):
        outputs = [m["content"].split(" as ")[1].split(" ")[0] for m in context.messages
                   if m["role"] == "tool" and "wrote artifact 'analysis' as " in m.get("content", "")]
        return result_step("Offline negative control.", {"analysis": outputs[-1]} if outputs else {}, refs(context))

    steps = [tool_step(*ops[i:i + 4]) for i in range(0, len(ops), 4)]
    steps.extend([tool_step(("data.query", {"sql": sql, "full_csv": True})), write, submit])
    steps.extend([result_step("Offline input audit only.")] * LIMITS.max_model_calls)
    return ScriptedModelAdapter(steps, max_output_tokens=4096), [name for name, _ in ops] + ["data.query", "artifacts.write"]


async def perform(case, bundle, out, live, *, extended_analysis=False):
    start = time.monotonic()
    run = dict(suite=agentic_dev.SUITE, case=case.id, denominator=1, limits_origin="Dara solver",
               limits=LIMITS.model_dump(mode="json"), status="failed", tasks=[], receipt={}, report=None,
               route="POST /tasks", model=paper_deepseek.MODEL if live else "scripted")
    run["input_sha256"], run["sources"] = case.fingerprint()
    # The output directory can contain the task ID. Keep all model-visible paths independent.
    with TemporaryDirectory(prefix="runtime-") as tmp:
        root = Path(tmp).resolve()
        workspace = root / "workspace"
        paths = [workspace / name for name, _ in case.data]
        refs = [f"file:{path}" for path in paths]
        async with AsyncExitStack() as stack:
            if live:
                model = await stack.enter_async_context(product.model_for(
                    None, paper_deepseek.MODEL, LIMITS.max_model_calls, False, formal_gpt=True,
                    extended_analysis=extended_analysis))
                if extended_analysis:
                    model.reserve_long_drafts()
                    run["draft_output_limit"] = model.max_draft_output_tokens
                run["solver_output_limit"] = model.max_output_tokens
                model.canaries = BLOCKED
            else:
                model = product.RecordingModel(ScriptedModelAdapter(), LIMITS.max_model_calls, BLOCKED)
            system, api, routes = await stack.enter_async_context(product_session(root, model, limits=LIMITS))
            for path, (_, raw) in zip(paths, case.data, strict=True):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
            if sorted(x for x in workspace.rglob("*") if x.is_file()) != sorted(paths):
                raise ValueError("workspace mismatch")
            connectors = system.gateway._connectors
            model.expected_analysis_goal = case.message()
            review = CsvReview(connectors["data.query"], case.message())
            connectors["data.query"] = review
            run["csv_review"] = review.audit
            for docx in (p for p in paths if p.suffix == ".docx"):
                doc = DocumentReader(connectors["files.read"], docx)
                connectors["files.read"] = doc
                run["docx"] = {"sha256": doc.sha, "lines": len(doc.lines),
                               "media": [{"name": name, "offset": offset, "sha256": h, "lines": len(pages)}
                                         for offset, (name, h, pages) in doc.images.items()]}
            # Single-sheet tabular workbooks remain on the normal SQL path.
            reader = PagedSources(connectors["files.read"], [
                p for p in paths if p.suffix != ".xlsx" or p.name == "TCGA-CDR-SupplementalTableS1.xlsx"])
            connectors["files.read"] = reader
            run["text_views"] = {p.relative_to(workspace).as_posix(): info for p, info in reader.metadata.items()}
            if not live:
                model.adapter, expected_tools = offline_model(paths, reader, case.message())
            request = {"goal": case.message(), "input_refs": refs, "capability_ref": "data_analysis@5",
                       "prefer_background": True, "limits": run["limits"],
                       "acceptance": {"required_artifacts": ["analysis"], "checks": [
                           {"id": key} for key in ("analysis_time_evidence", "chart_provenance", "report_numbers")]}}
            submitted = await api.post("/tasks", json=request, headers={"Idempotency-Key": "workspace-turn"})
            if submitted.status_code != 202:
                raise ValueError(f"task request failed {submitted.status_code} {submitted.text[:180]}")
            worker = system.worker(lanes=[RunLane.BACKGROUND])
            report = await product.run_with_request(worker, submitted.json()["task_id"], case.message())
            if report is None or report.task_id != submitted.json()["task_id"]:
                raise ValueError("worker did not claim this task")
            task = await product.record_task(api, system, report)
            run.update(tasks=[task], model_inputs=model.calls, adapter_calls=len(model.calls), product_routes=routes)
            if not live:
                contexts = model.adapter.calls
                if not contexts:
                    write_json(out / "offline-errors.json", run)
                    raise ValueError("offline worker stopped before first model context")
                first = "\n".join(str(m.get("content", "")) for m in contexts[0].messages)
                inputs = [str(p) in first for p in paths]
                actions = [s for s in task["steps"] if s["type"] == "tool_action"]
                ok = [s["tool"] for s in actions if s["status"] == "succeeded"]
                run["audit"] = dict(visible_paths=inputs, goal_visible=contexts[0].messages[1]["content"] == case.message(),
                                    goal_sha256=model.calls[0]["goal_sha256"],
                                    connected=ok.count("data.connect"), read=ok.count("files.read"),
                                    queries=ok.count("data.query"), source_files=len(paths))
                if not all(inputs) or not run["audit"]["goal_visible"] or ok != expected_tools or any(
                        c["blocked_fixture_label"] for c in model.calls):
                    write_json(out / "offline-errors.json", run)
                    print(run["audit"], [s["tool"] for s in actions if s["status"] != "succeeded"])
                    for ctx in contexts:
                        for m in ctx.messages:
                            if m.get("role") == "tool" and "failed" in str(m.get("content", "")).lower():
                                print(str(m["content"])[:180])
                    raise ValueError("offline input audit failed")
            if task["status"] == "succeeded" and product.is_verified(task):
                dest = out / "product"
                dest.mkdir()
                raw = (await api.get(f"/artifacts/{task['result_ref']}")).raise_for_status().content
                (dest / "report.md").write_bytes(raw)
                run["report"] = {"ref": task["result_ref"], "file": "report.md", "sha256": digest(raw)}
                try:
                    run["receipt"]["export"] = await data_delivery.export_table(api, task, dest)
                except data_delivery.TableExportUnavailable as exc:
                    run["receipt"]["export"] = {"status": "unavailable", "reason": str(exc)}
                else:
                    run["status"] = "delivered" if live else "checked"
            if not live and run["status"] != "checked":
                write_json(out / "offline-errors.json", run)
                raise ValueError("offline CSV export check failed")
    run["elapsed_sec"] = round(time.monotonic() - start, 3)
    return run


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=("prepare", "check", "solve", "grade", "control"))
    for name in ("work", "data", "out", "bundle"):
        p.add_argument("--" + name, required=True, type=Path)
    p.add_argument("--trial", type=Path)
    p.add_argument("--check", type=Path)
    p.add_argument("--case", choices=agentic_dev.CASES, required=True)
    p.add_argument("--deepseek", action="store_true")
    p.add_argument("--extended-analysis", action="store_true",
                   help="allow up to 8192 tokens in the DeepSeek draft stage within the same total budget")
    args = p.parse_args()
    live = args.phase == "solve"
    if args.extended_analysis and not live:
        p.error("--extended-analysis applies only to solve")
    grading = args.phase in ("grade", "control")
    if args.deepseek != live or bool(args.trial) != grading or bool(args.check) != live:
        p.error("solve requires --check and --deepseek, grade/control require --trial")
    work, bundle, out = args.work.resolve(), args.bundle.resolve(), args.out.resolve()
    source = work / "upstream/testbed"
    case, row = full_case(source, args.data.resolve() / "official", bundle, args.case)
    if live:
        proof = json.loads((args.check / "run.json").read_bytes())
        if (proof["status"] != "checked" or proof["input_sha256"] != case.fingerprint()[0]
                or proof["source_sha256"] != digest(Path(__file__).read_bytes())
                or product.selected_model() != paper_deepseek.MODEL or not os.environ.get(paper_deepseek.KEY)):
            raise ValueError("input audit or solver profile mismatch")
    out.mkdir(parents=True, exist_ok=False)
    if grading:
        control = args.phase == "control"
        agentic_dev.export(args.trial, case, out / "submission", offline_control=control)
        score = agentic_dev.evaluate(source, work / "judge-lib", row, out)
        if control:
            if score != 0:
                raise ValueError("unexpected native verdict for negative control")
            result = dict(status="offline_negative_control", case=case.id, score=None,
                          control_score=score, model_calls=0, version="v1.2.3", split="dev")
        else:
            result = dict(status="graded", case=case.id, score=score, version="v1.2.3", split="dev")
    else:
        write_json(out / "visible.json", dict(question=case.message(), files=case.fingerprint()[1]))
        if args.phase == "prepare":
            write_json(out / "status.json", dict(status="prepared", case=case.id))
            return
        run = asyncio.run(perform(case, bundle, out, live, extended_analysis=args.extended_analysis))
        run["source_sha256"] = digest(Path(__file__).read_bytes())
        write_json(out / "run.json", run)
        result = dict(status=run["status"], case=case.id, calls=run["adapter_calls"])
    write_json(out / "status.json", result)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
