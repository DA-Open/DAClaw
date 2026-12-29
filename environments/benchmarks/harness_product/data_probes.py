"""Bounded real-model probes for data benchmark protocols and components."""
from argparse import ArgumentParser
import asyncio
import csv
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import pyarrow as pa
import pyarrow.csv as arrow_csv
import pyarrow.parquet as parquet

from harness.contracts import Limits
from harness.dialogue_attachments import TABLE_LIMIT

from .extended_data import _DV_CASE, _data_root, _independent_judge, _rows
from .native_data import _project, _read_input, _select, add_model_arguments, model_path, resolve_model_arguments
from .personal_common import new_conversation, product_turn
from .product import model_for, write_json
from .session import product_session


SUITES = ("dataclawbench", "datascibench", "spider2", "dv-world", "bird-interact")
DV_COLUMNS = ("Type", "Low (0-10)", "Medium (10-50)", "High (50-100)", "Very High (100+)", "Avg Comments")
CLAWSOURCES = ("assets/database/enterprise/company_profile.csv",
               "assets/database/enterprise/company_operation_status.csv",
               "assets/database/bilingual_translation_english_chinese.json")
_BOUND_COMPONENTS = {"dataclawbench", "dv-world", "spider2"}


@dataclass
class Probe:
    kind: str
    message: str
    files: list = field(default_factory=list)
    inputs: dict = field(default_factory=dict)
    columns: tuple = ()
    blockers: list = field(default_factory=list)


def _parquet(table):
    stream = BytesIO()
    parquet.write_table(table, stream, compression="zstd")
    return stream.getvalue()


def _csv_table(body):
    header = next(csv.reader([body.split(b"\n", 1)[0].decode("utf-8-sig")]))
    return arrow_csv.read_csv(BytesIO(body), convert_options=arrow_csv.ConvertOptions(
        column_types={key: pa.string() for key in header}, strings_can_be_null=False,
    ))


def _aliases(body):
    glossary = json.loads(body)
    return pa.Table.from_pylist([{"kind": kind, "chinese": original, "english": alias}
                                 for kind, mapping in glossary.items() for original, aliases in mapping.items()
                                 for alias in (aliases if isinstance(aliases, list) else [aliases])])


def _indicator_catalog(table):
    keys = ["secondTargetNum", "targetName", "targetUnit"]
    grouped = table.select(keys).group_by(keys).aggregate([("targetName", "count")])
    return grouped.sort_by([(name, "ascending") for name in keys])


def _dataclaw(root, case_id, *, indicator_catalog=False):
    case = _select(root, "dataclawbench", case_id)
    available = {item.path.removeprefix("lfs/"): item for item in case.inputs}
    missing = list(case.missing) + [source for source in CLAWSOURCES if source not in available]
    if missing:
        return Probe("enterprise_source_subset", case.prompt, blockers=missing)
    files, mapping = [], []
    for source in CLAWSOURCES:
        item = available[source]
        _, raw = _read_input(root, item)
        table = _csv_table(raw) if source.endswith(".csv") else _aliases(raw)
        payload = _parquet(table)
        name = Path(source).stem + ".parquet"
        files.append((name, payload))
        mapping.append({"source": source, "name": name, "rows": table.num_rows,
                        "source_sha256": sha256(raw).hexdigest(), "upload_sha256": sha256(payload).hexdigest()})
        if indicator_catalog and source == CLAWSOURCES[1]:
            catalog = _indicator_catalog(table)
            payload = _parquet(catalog)
            files.append(("indicator_catalog.parquet", payload))
            mapping.append({"source": source, "name": "indicator_catalog.parquet", "rows": catalog.num_rows,
                            "source_sha256": sha256(raw).hexdigest(), "upload_sha256": sha256(payload).hexdigest()})
    message = (case.prompt + "\n\nThe selected source tables are read-only Parquet representations of the enterprise "
               "profile, year-specific operating indicators, and bilingual glossary from the original database directory. "
               "CSV fields retain their original strings. Use exact matching and cast measures when needed. "
               "Place just the requested answer under ## Answer and submit the supporting query as evidence.")
    if indicator_catalog:
        message += (" The indicator catalog lists all observed labels and units keyed by the original indicator code, "
                    "with source row counts and no company values. When a label match is absent for an entity, check "
                    "other labels under the same indicator code before concluding that the data is unavailable.")
    return Probe("enterprise_source_subset", message, files, {"source_mapping": mapping,
                 "declared_workspace_files": len(case.inputs)})


def _dv(root, case_id):
    if case_id != _DV_CASE.name:
        return Probe("query_table_component", "", blockers=["Only dv-evol-001 has a staged local table and evaluator."])
    folder = root / _DV_CASE
    raw = (folder / "data_new.csv").read_bytes()
    message = ((folder / "task.md").read_text(encoding="utf-8-sig").strip() +
               "\n\nFor this table-only subtask, generate the data behind the revised chart via a single result query. "
               f"Return exactly these column aliases in order: {json.dumps(DV_COLUMNS)}. "
               "Keep the numeric percentages and means unformatted in the query result. Under ## Answer describe "
               "the table briefly without adding unsupported numeric statements. Submit the query as evidence.")
    return Probe("query_table_component", message, [("data_new.csv", raw)],
                 {"visual_reference_attached": False}, DV_COLUMNS)


def _bird(root, case_id):
    case, = (row for row in _rows(root / "hf/bird_interact_data.jsonl") if row["instance_id"] == case_id)
    if case["category"] != "Query":
        return Probe("initial_clarification", "", blockers=["This probe supports Query cases only."])
    name = Path(case["selected_database"]).name
    raw_schema = (root / "hf" / name / f"{name}_schema.txt").read_text(encoding="utf-8-sig")
    definitions = re.findall(r"(?im)^CREATE TABLE\b[\s\S]*?^\);", raw_schema)
    schema = "\n\n".join(definitions)
    message = (case["amb_user_query"].strip() + f"\n\nOnly the documented schema for {name} is attached. "
               "The database cannot be queried in this turn.\n\n" + schema)
    blockers = []
    if not definitions or len(definitions) != len(re.findall(r"(?im)^CREATE TABLE\b", raw_schema)):
        blockers.append("The public schema could not be extracted without example rows.")
    if len(message) > 8000:
        blockers.append("The public DDL plus turn exceeds the daily message limit.")
    return Probe("initial_clarification", message, inputs={"database": name, "schema_chars": len(schema),
                 "ddl_tables": len(definitions), "sample_rows_attached": False}, blockers=blockers)


def _prepare(root, dataset, case_id, *, indicator_catalog=False):
    if dataset == "dataclawbench":
        return _dataclaw(root, case_id, indicator_catalog=indicator_catalog)
    if dataset == "dv-world":
        return _dv(root, case_id)
    if dataset == "bird-interact":
        return _bird(root, case_id)
    from . import native_data_components as components

    kind, message, inputs, blockers = components.prepare(dataset, root, case_id)
    return Probe(kind, message, inputs=inputs, blockers=blockers)


@dataclass
class _OutputFormat:
    """Apply Dara's output convention before the Worker records and sizes its context."""
    builder: object
    instruction: str

    async def build(self, task, profile, lease):
        context = await self.builder.build(task, profile, lease)
        first, *rest = context.messages
        if first["role"] != "system":
            raise ValueError("Missing Dara system context")
        policy = {**first, "content": first["content"] + "\n\n" + self.instruction}
        return context.model_copy(update={"messages": [policy, *rest]})


async def _ask(runtime, model, message, limits, *, output_format=None):
    async with product_session(runtime, model, limits=limits) as (system, api, routes):
        if output_format:
            system.builder = _OutputFormat(system.builder, output_format)
        cid = await new_conversation(api, "Public data task")
        # Keep the public request separate from the Worker's generated brief.
        turn = await product_turn(system, api, cid, message, "public-data-task",
                                  workspace=("", "") if output_format else None)
        return {"answer": turn["reply"].get("text", ""), "reply_status": turn["reply"]["status"],
                "preview_truncated": bool(turn["reply"].get("preview_truncated")),
                "verified": turn["verified"], "task": turn["task"], "receipt": turn["receipt"],
                "routes": routes, "model_calls": model.calls}


async def _score(root, dataset, case_id, evidence, out):
    if dataset == "bird-interact":
        return None
    if dataset in _BOUND_COMPONENTS and (evidence.get("dataset"), evidence.get("task_id")) != (dataset, case_id):
        raise ValueError("component submission belongs to a different task")
    target = out / "score.json"
    if dataset == "dv-world":
        component = evidence.get("query_component", {})
        if not evidence["verified"] or component.get("cited_in_verified_reply") is not True or not component.get("csv"):
            return None
        (out / "candidate.csv").write_text(component["csv"], encoding="utf-8", newline="")
        await _independent_judge(str(Path(__file__).with_name("extended_data_grader.py")), "dv-table",
                                 str(root / "source.zip"), str(root / "hf/DV-Evol/gold" / case_id / "gold.csv"),
                                 str(out / "candidate.csv"), str(target))
    else:
        if not evidence["verified"] or not evidence["answer"]:
            return None
        if dataset == "dataclawbench" and not any(
                step["tool"] == "data.query" and step["status"] == "succeeded" for step in evidence["tool_results"]):
            return None
        candidate = out / "candidate.json"
        write_json(candidate, {"id": case_id, "answer": evidence["answer"]})
        await _independent_judge(str(Path(__file__).with_name("native_data_components.py")), dataset,
                                 str(root), str(candidate), str(target))
    score = json.loads(target.read_bytes())
    if score.get("id", score.get("case")) != case_id:
        raise ValueError("component score belongs to a different task")
    return score


def _outcome(dataset, evidence, score):
    if score is not None:
        if dataset == "spider2":
            return "schema_checked"
        if score.get("scored") is False or score.get("upstream_metric_executed") is False:
            return "delivered_unscored"
        return "component_scored"
    return "delivered_unscored" if evidence["verified"] else "product_unverified"


def _usage(evidence):
    steps = [step for step in evidence["task"]["steps"] if step["type"] == "model_call"]
    return {"model_calls": len(evidence["model_calls"]),
            "input_tokens": sum(step.get("input_tokens") or 0 for step in steps),
            "output_tokens": sum(step.get("output_tokens") or 0 for step in steps)}


async def _run(args, *, grade_after=True):
    dataset = args.dataset
    root = (_data_root(args.data, dataset) if dataset in {"dv-world", "bird-interact"}
            else args.data / "official" / dataset).resolve()
    out = args.output.resolve()
    probe = _prepare(root, dataset, args.case_id, indicator_catalog=args.indicator_catalog)
    out.mkdir(parents=True, exist_ok=False)
    files = [{"name": name, "size": len(body), "sha256": sha256(body).hexdigest()} for name, body in probe.files]
    if any(file["size"] > TABLE_LIMIT for file in files):
        probe.blockers.append("An input exceeds the normal project upload limit.")
    if len(probe.message) > 8000 and not probe.blockers:
        probe.blockers.append("The input exceeds the daily message limit.")
    visible = {"message": probe.message, "files": files, **probe.inputs}
    write_json(out / "visible-input.json", visible)
    summary = {"dataset": dataset, "id": args.case_id, "scope": probe.kind, "blockers": probe.blockers,
               "benchmark_aggregate": False, "full_protocol_evaluated": False}
    if args.command == "rescore" and not probe.blockers:
        run = args.run.resolve()
        if json.loads((run / "visible-input.json").read_bytes()) != visible:
            raise ValueError("saved run inputs differ from this benchmark probe")
        evidence = json.loads((run / "product-evidence.json").read_bytes())
        if dataset in _BOUND_COMPONENTS and "dataset" not in evidence and "task_id" not in evidence:
            previous = json.loads((run / "summary.json").read_bytes())
            if (previous.get("dataset"), previous.get("id")) != (dataset, args.case_id):
                raise ValueError("saved run belongs to a different task")
            evidence.update(dataset=dataset, task_id=args.case_id)
        score = await _score(root, dataset, args.case_id, evidence, out)
        summary.update(path="offline_rescore", source_run=str(run), new_model_calls=0, **_usage(evidence),
                       product_verified=evidence["verified"], score=score, status=_outcome(dataset, evidence, score))
    elif args.command == "solve" and not probe.blockers:
        cap = 1 if not probe.files else 10
        limits = Limits(max_model_calls=cap, max_total_tokens=100_000, max_tool_calls=12, timeout_sec=180)
        with TemporaryDirectory(prefix="runtime-") as temporary:
            runtime = Path(temporary).resolve()
            async with model_for(args.model_url, args.model, cap, False, formal_gpt=args.formal_gpt) as model:
                evidence = (await _project(runtime, model, probe.message, probe.files, [], limits=limits,
                                           query_columns=probe.columns) if probe.files
                            else await _ask(runtime, model, probe.message, limits))
        if dataset in _BOUND_COMPONENTS:
            evidence.update(dataset=dataset, task_id=args.case_id)
        write_json(out / "product-evidence.json", evidence)
        summary.update(path=model_path(args), model=args.model, **_usage(evidence), product_verified=evidence["verified"])
        try:
            score = await _score(root, dataset, args.case_id, evidence, out) if grade_after else None
        except (RuntimeError, TimeoutError) as error:
            summary.update(status="scoring_failed", scoring_error=str(error))
        else:
            summary.update(score=score, status=_outcome(dataset, evidence, score))
    else:
        summary["status"] = "blocked" if probe.blockers else "inputs_ready"
    write_json(out / "summary.json", summary)
    return summary


def main():
    parser = ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    for command in ("inspect", "solve", "rescore"):
        sub = actions.add_parser(command)
        sub.add_argument("dataset", choices=SUITES)
        sub.add_argument("case_id")
        sub.add_argument("--data", type=Path, required=True)
        sub.add_argument("--output", type=Path, required=True)
        sub.add_argument("--indicator-catalog", action="store_true", help="attach aggregate DataClaw indicator labels")
        if command == "solve":
            add_model_arguments(sub)
        if command == "rescore":
            sub.add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    if args.indicator_catalog and args.dataset != "dataclawbench":
        parser.error("--indicator-catalog applies to dataclawbench only")
    if args.command == "solve":
        resolve_model_arguments(parser, args)
    result = asyncio.run(_run(args))
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 1 if result["status"] in {"blocked", "product_unverified", "scoring_failed"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
