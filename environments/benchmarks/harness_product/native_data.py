"""Inspect local task copies or run an isolated daily project analysis turn."""
from argparse import ArgumentParser
import asyncio
from collections import Counter
import csv
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from .data_delivery import TableExportUnavailable, verified_query_refs
from .demo import tool_text
from .extended_data import _independent_judge
from .native_data_inputs import (Archive, DATASETS, DS_ARCHIVE, DS_REVIEWED_INPUTS, DS_SOURCE_SHA, LFS,
                                 disk_path, inspect_cases, sha256_file)
from .product import (FORMAL_MODEL, RecordingModel, is_verified, loopback_url, model_for, published_reply_text,
                      record_task, run_with_request, upload_sources, write_json)
from .session import product_session


LIMITS = Limits(max_model_calls=24, max_total_tokens=40_000, max_tool_calls=22, timeout_sec=180)
# A separately opted-in Dara sample profile. These are local limits, not leaderboard settings.
DATAAGENT_LIMITS = Limits(max_model_calls=20, max_total_tokens=240_000, max_tool_calls=24, timeout_sec=600)
DATAAGENT_INPUTS = {
    "query_stockindex/query1": "3559e110c1a65d3a208d1f43d0db9c53edee3ce53f0985f85bf6c2d5d074222c",
    "query_stockindex/query2": "feb9e267e24c3440f5d8d0fa472afe219cd9c7901baf0850169afe843f02fba4",
    "query_stockindex/query3": "a9bca1f13e1b1d7dd74b1a7012f034e7247e149c84505ae13c32570cb59b157a",
}
QUERY_REF = re.compile(r"^query_ref: (\S+)$", re.MULTILINE)


def _root(data, dataset):
    return (data / "official" / dataset).resolve()


def _select(root, dataset, case_id):
    case = next((item for item in inspect_cases(dataset, root) if item.id == case_id), None)
    if case is None:
        raise ValueError(f"unknown case: {case_id}")
    return case


def _summary(cases):
    tasks = [case for case in cases if case.details.get("record_kind") != "hub_manifest_file"]
    return {"tasks": len(tasks), "hub_manifest_files": len(cases) - len(tasks),
            "splits": dict(Counter(case.split for case in tasks)),
            "questions_available": sum(bool(case.prompt) for case in tasks),
            "without_known_missing_inputs": sum(bool(case.prompt) and not case.missing for case in tasks),
            "runner_candidates": sum(case.ready for case in tasks),
            "input_review_required_candidates": sum(case.ready and case.details.get("requires_input_review", False)
                                                    for case in tasks)}


def _read_input(root, item):
    if item.origin == "disk":
        path = disk_path(root, item.path)
        if path.stat().st_size != item.size:
            raise ValueError(f"input size changed after inspection: {item.path}")
        raw = path.read_bytes()
    elif item.origin == "archive":
        with ZipFile(root / "source.zip") as archive:
            raw = Archive(archive).read(item.path)
    elif item.origin == "dsbench_archive":
        with ZipFile(root / "source.zip") as archive:
            with ZipFile(BytesIO(Archive(archive).read(DS_ARCHIVE))) as data:
                raw = data.read(item.path)
    elif item.origin == "dsbench_release":
        with ZipFile(disk_path(root, "data_analysis/data.zip")) as data:
            raw = data.read(item.path)
    else:
        raise ValueError(f"unsupported input origin: {item.origin}")
    if len(raw) != item.size or raw.startswith(LFS) or (item.digest and sha256(raw).hexdigest() != item.digest):
        raise ValueError(f"input changed after inspection: {item.path}")
    return item.upload_name, raw


def _solve_inputs(root, case):
    files = [_read_input(root, item) for item in case.inputs]
    visible = {"question": case.prompt,
               "files": [{"name": name, "sha256": sha256(body).hexdigest(), "size": len(body)}
                         for name, body in files]}
    return files, visible


def _control_model(binding, source_count, sql):
    def connect(index):
        source = binding[index]
        return tool_step(("data.connect", {"path": source["path"], "name": f"input_{index + 1}"}))

    def write(ctx):
        text = tool_text(ctx)
        references = QUERY_REF.findall(text)
        # The daily verifier requires a period cell even for a whole snapshot.
        tables = [line.strip() for line in text.splitlines() if line.startswith("| ")]
        if len(references) != 1 or len(tables) != 2 or tables[0] != "| period | answer |" or tables[1].count("|") != 3:
            return result_step("The query did not return one verifiable scalar answer.", {})
        period, answer = [cell.strip() for cell in tables[1][1:-1].split("|")]
        if not answer:
            return result_step("The query returned an empty answer.", {})
        binding.append({"query": references[0], "answer": answer, "period": period})
        computed = binding[-1]
        citation = {"label": "result", "query_ref": computed["query"], "column": "answer",
                    "row": 0, "period": period}
        numeric = re.fullmatch(r"[+-]?\d+(?:\.\d+)?", answer)
        marker = f"<!-- da-ref: {json.dumps(citation)} -->" if numeric else ""
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown",
                                              "content": f"## Answer\n{answer}{marker}\n\n## Evidence\n{computed['query']}\n"}))

    def finish(ctx):
        artifact, = re.findall(r"wrote artifact.+? as (art_[a-zA-Z0-9]+)", tool_text(ctx))
        computed = binding[-1]
        step = result_step("Analysis completed.", {"analysis": artifact}, [computed["query"]])
        return step.model_copy(update={"candidate": step.candidate.model_copy(update={"time_intent": "recompute"})})

    steps = [lambda _, index=index: connect(index) for index in range(source_count)]
    query = f"SELECT 'full snapshot' AS period, answer FROM ({sql.removesuffix(';')}) AS operator_input"
    return RecordingModel(ScriptedModelAdapter([*steps, tool_step(("data.query", {"sql": query})), write, finish]),
                          LIMITS.max_model_calls, ())


def _query_diagnostic(results):
    queries = [r for r in results if r["tool"] == "data.query"]
    for index, step in enumerate(queries):
        if step["status"] == "succeeded":
            continue
        error = step["result"].get("error") or {}
        message = (error.get("message") or "").lower()
        # Engine errors often include the offending column or table in their detail.
        patterns = (("sql may not name a file path", "path_literal"), ("conversion error", "conversion"),
                    ("parser error", "syntax"), ("column", "column"), ("table", "table"))
        reason = next((kind for marker, kind in patterns if marker in message), "unclassified")
        return {"first_failure": index + 1, "reason": reason,
                "later_query_succeeded": any(q["status"] == "succeeded" for q in queries[index + 1:])}
    return None


async def _project(runtime, model, prompt, files, binding, *, limits=LIMITS, query_columns=()):
    model.expected_analysis_goal = prompt
    async with product_session(runtime, model, limits=limits) as (system, api, routes):
        project = (await api.post("/projects", json={"name": "Data analysis"})).raise_for_status().json()
        sources = await upload_sources(api, project["id"], files)
        sources_by_name = {item["name"]: item for item in sources}
        binding.extend(sources_by_name[name] for name, _ in files)
        conversation = (await api.post("/conversations", json={"project_id": project["id"]})).raise_for_status().json()
        endpoint = f"/conversations/{conversation['id']}/messages"
        # This protocol consumes a text answer and query evidence, never rendered artifacts.
        request = {"mode": "analysis", "analysis_output": "markdown", "text": prompt,
                   "source_ids": [item["id"] for item in binding]}
        receipt = (await api.post(endpoint, json=request, headers={"Idempotency-Key": "analysis"})).raise_for_status().json()
        report = await run_with_request(system.worker(), receipt["task_id"], prompt)
        if report is None or report.task_id != receipt["task_id"]:
            raise RuntimeError("the Worker did not claim the submitted project turn")
        task = await record_task(api, system, report)
        page = (await api.get(endpoint, params={"around": receipt["reply_id"]})).raise_for_status().json()
        reply, = (item for item in page["items"] if item["id"] == receipt["reply_id"])
        published = reply["status"] == "succeeded" and task["status"] == "succeeded" and is_verified(task)
        text = await published_reply_text(api, endpoint, reply, task["result_ref"]) if published else reply.get("text")
        answer = (text or "").strip()
        tool_results = []
        for step in task["steps"]:
            if step["type"] == "tool_action" and (ref := step.get("result_ref")):
                response = (await api.get(f"/artifacts/{ref}")).raise_for_status()
                tool_results.append({"tool": step["tool"], "status": step["status"], "result": response.json()})
        query = next((item for item in binding if "query" in item), None)
        query_csv = None
        if query and task["status"] == "succeeded":
            meta = (await api.get(f"/artifacts/{query['query']}")).raise_for_status().json()
            query_csv = (await api.get(f"/artifacts/{meta['csv_ref']}")).raise_for_status().text
            rows = list(csv.reader(StringIO(query_csv)))
            if (meta["row_count"] != 1 or meta["row_count_capped"] or
                    rows != [["period", "answer"], [query["period"], answer]] or query["answer"] != answer):
                raise RuntimeError("operator control reply differs from the persisted scalar query result")
        verified = published and bool(answer)
        component = None
        if query_columns:
            try:
                cited_queries = verified_query_refs(task) if verified else set()
            except TableExportUnavailable as error:
                component = {"error": str(error)}
            else:
                component = await _query_component(api, tool_results, query_columns, cited_queries)
        return {"receipt": receipt, "task": task, "routes": routes, "reply_status": reply["status"],
                "verified": verified,
                "model_calls": model.calls, "tool_results": tool_results, "answer": answer,
                "query_diagnostic": _query_diagnostic(tool_results),
                "operator_query_ref": query["query"] if query else None, "operator_query_csv": query_csv,
                **({"query_component": component} if query_columns else {})}


async def _query_component(api, results, columns, cited_queries):
    for step in reversed(results):
        if step["tool"] != "data.query" or step["status"] != "succeeded":
            continue
        data = step["result"].get("data") or {}
        if tuple(data.get("columns", [])) != columns or not data.get("query_ref"):
            continue
        ref = data["query_ref"]
        if ref not in cited_queries:
            continue
        response = await api.get(f"/artifacts/{ref}")
        if not response.is_success:
            return {"query_ref": ref, "error": f"query artifact HTTP {response.status_code}"}
        meta = response.json()
        response = await api.get(f"/artifacts/{meta['csv_ref']}")
        if not response.is_success:
            return {"query_ref": ref, "error": f"CSV artifact HTTP {response.status_code}"}
        rows = list(csv.reader(StringIO(response.text)))
        if (meta["row_count_capped"] or len(rows) != meta["row_count"] + 1 or not rows or
                tuple(rows[0]) != columns or any(len(row) != len(columns) for row in rows)):
            return {"query_ref": ref, "error": "CSV does not match the uncapped query receipt"}
        return {"query_ref": ref, "row_count": meta["row_count"], "csv": response.text,
                "cited_in_verified_reply": True}
    return {"error": "no eligible query returned the required output columns"}


def _dataagent_sample(args):
    if not getattr(args, "dataagent_sample", False):
        return False
    if args.dataset != "dataagentbench" or args.case_id not in DATAAGENT_INPUTS:
        raise ValueError("the DataAgentBench sample profile requires a reviewed StockIndex task")
    if args.command == "solve" and not getattr(args, "deepseek", False):
        raise ValueError("the DataAgentBench sample profile requires --deepseek")
    return True


def _dataagent_request(prompt):
    return {"question": prompt, "limits": DATAAGENT_LIMITS.model_dump(mode="json"), "limits_origin": "Dara solver"}


def _choice_submission(text: str) -> str:
    """Exclude a trailing internal receipt only when the entire answer is one choice."""
    match = re.fullmatch(r"([A-Za-z])\.?\s+\[query_ref: (?:【已隐藏】|art_[0-9a-f]{32})\]", text.strip())
    return match[1] if match else text


async def _execute(args, root, case, files):
    out = args.output
    bindings = []
    with TemporaryDirectory(prefix="runtime-") as temp:
        runtime = Path(temp).resolve()
        if args.command == "control":
            sql = args.sql.read_text(encoding="utf-8-sig").strip()
            model = _control_model(bindings, len(files), sql)
            result = await _project(runtime, model, case.prompt, files, bindings)
        else:
            sample = _dataagent_sample(args)
            limits = DATAAGENT_LIMITS if sample else LIMITS
            prompt = case.prompt
            if getattr(args, "dataset", None) == "dsbench":
                    prompt += ("\n\nOutput contract: In the Answer section of the report, give only the option "
                               "letter for a multiple choice question, or the numeric result alone for a numeric "
                               "question. Keep required citation markers. Put the method in Evidence.")
            request = (_dataagent_request(case.prompt) if sample else
                       {"question": prompt,
                        "limits": limits.model_dump(mode="json")})
            write_json(out / "solver-request.json", request)
            async with model_for(args.model_url, args.model, limits.max_model_calls, False,
                                 formal_gpt=args.formal_gpt, extended_analysis=sample) as model:
                result = await _project(runtime, model, request["question"], files, bindings,
                                        **({"limits": limits} if sample else {}))
    if getattr(args, "dataset", None) == "dsbench" and result["verified"]:
        submission = _choice_submission(result["answer"])
        if submission != result["answer"]:
            result["published_answer"] = result["answer"]
            result["answer"] = submission
    write_json(out / "product-evidence.json", result)
    return result


async def _score(dataset, root, case_id, answer, out, *, reviewed_only=True):
    pins = ()
    if dataset == "dsbench" and reviewed_only:
        if case_id not in DS_REVIEWED_INPUTS:
            raise ValueError("DSBench task has no approved input review")
        pins = (DS_SOURCE_SHA,)
    candidate = out / "candidate.json"
    result = out / "score.json"
    write_json(candidate, {"id": case_id, "answer": answer})
    await _independent_judge(str(Path(__file__).with_name("native_data_grader.py")), dataset, str(root),
                             str(candidate), str(result), *pins)
    return json.loads(result.read_bytes())


async def _run(args, *, grade_after=True):
    out = args.output.resolve()
    args.output = out
    if args.command == "inspect":
        selected = DATASETS if args.dataset == "all" else (args.dataset,)
        results = {dataset: inspect_cases(dataset, _root(args.data, dataset)) for dataset in selected}
        out.mkdir(parents=True, exist_ok=False)
        summary = {dataset: _summary(cases) for dataset, cases in results.items()}
        for dataset, cases in results.items():
            write_json(out / f"{dataset}.json", [case.inventory() for case in cases])
        write_json(out / "summary.json", summary)
        return summary

    root = _root(args.data, args.dataset)
    expected = getattr(args, "reviewed_digest", None)
    if _dataagent_sample(args):
        expected = DATAAGENT_INPUTS[args.case_id]
    if args.dataset == "dsbench" and args.command in {"control", "solve"} and args.reviewed_inputs:
        expected = expected or DS_REVIEWED_INPUTS.get(args.case_id)
    if args.dataset == "dsbench" and expected:
        if expected != DS_REVIEWED_INPUTS.get(args.case_id):
            raise ValueError("DSBench task has no matching input review")
        if sha256_file(disk_path(root, "source.zip")) != DS_SOURCE_SHA:
            raise ValueError("reviewed DSBench source archive changed")
    case = _select(root, args.dataset, args.case_id)
    if expected and args.dataset == "dsbench" and case.details.get("attachment_archive") != DS_ARCHIVE:
        raise ValueError("reviewed DSBench inputs require the original attachment archive")
    pending_review = (args.command in {"control", "solve"} and case.details.get("requires_input_review") and
                      not args.reviewed_inputs)
    if not case.ready or pending_review:
        out.mkdir(parents=True, exist_ok=False)
        result = {"status": "blocked", "pending_input_review": bool(pending_review), **case.inventory()}
        write_json(out / "summary.json", result)
        return result
    files, visible = _solve_inputs(root, case)
    if expected and sha256(json.dumps(visible, sort_keys=True).encode()).hexdigest() != expected:
        raise ValueError("reviewed sample question or workbook changed")
    out.mkdir(parents=True, exist_ok=False)
    write_json(out / "visible-input.json", visible)
    if args.command == "prepare":
        if _dataagent_sample(args):
            write_json(out / "solver-request.json", _dataagent_request(case.prompt))
        paths = out / "inputs"
        paths.mkdir()
        for name, content in files:
            (paths / name).write_bytes(content)
        return {"status": "prepared", "id": case.id, "inputs": str(paths)}

    result = await _execute(args, root, case, files)
    queried = any(call["tool"] == "data.query" and call["status"] == "succeeded" for call in result["tool_results"])
    score = None
    if grade_after and result["verified"] and queried:
        score = await _score(args.dataset, root, case.id, result["answer"], out, reviewed_only=bool(expected))
    summary = {"dataset": args.dataset, "id": case.id, "status": "scored" if score and score["scored"] else
               "verified_unscored" if result["verified"] else "product_unverified",
               "path": "operator_sql_control" if args.command == "control" else model_path(args),
               "model": args.model if args.command == "solve" else None,
               "model_calls": len(result["model_calls"]) if args.command == "solve" else 0,
               "product_verified": result["verified"], "successful_data_query": queried,
               "grading_scope": case.grading if score else None,
               "score": score, "benchmark_aggregate": False}
    write_json(out / "summary.json", summary)
    return summary


def add_model_arguments(parser):
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument("--model-url", type=loopback_url, help="numeric loopback OpenAI-compatible base URL")
    transport.add_argument("--formal-gpt", action="store_true", help="use the managed formal GPT preset")
    transport.add_argument("--deepseek", action="store_true", help="use the fixed DeepSeek profile with DEEPSEEK_KEY")
    parser.add_argument("--model", help="model name for --model-url")


def resolve_model_arguments(parser, args):
    if getattr(args, "deepseek", False):
        from . import paper_deepseek
        from .product import selected_model
        import os
        if (args.model is not None or os.getenv("DARA_EVAL_FORMAL_KEY_ENV") != paper_deepseek.KEY
                or selected_model() != paper_deepseek.MODEL):
            parser.error("--deepseek needs DARA_EVAL_FORMAL_KEY_ENV=DEEPSEEK_KEY and no --model override")
        args.model = paper_deepseek.MODEL
        args.formal_gpt = True
    elif args.formal_gpt:
        if args.model is not None:
            parser.error("--model is only valid with --model-url")
        args.model = FORMAL_MODEL
    elif not args.model or not args.model.strip():
        parser.error("--model-url requires --model")


def model_path(args):
    if getattr(args, "deepseek", False):
        return "product_deepseek"
    return "product_formal_gpt" if args.formal_gpt else "product_loopback_model"


def main():
    parser = ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    for action in ("inspect", "prepare", "solve", "control"):
        sub = actions.add_parser(action)
        sub.add_argument("dataset", choices=(*DATASETS, "all") if action == "inspect" else DATASETS)
        sub.add_argument("--data", type=Path, required=True, help="Dara-Benchmarks root containing official/")
        sub.add_argument("--output", type=Path, required=True, help="new output directory")
        if action != "inspect":
            sub.add_argument("case_id")
        if action in {"solve", "control"}:
            sub.add_argument("--reviewed-inputs", action="store_true", help="attest that the DSBench inputs were checked for solutions")
        if action in {"prepare", "solve"}:
            sub.add_argument("--dataagent-sample", action="store_true",
                             help="reviewed StockIndex inputs with a separate local Dara budget")
        if action == "solve":
            add_model_arguments(sub)
        if action == "control":
            sub.add_argument("--sql", type=Path, required=True, help="operator SQL returning one scalar answer")
    args = parser.parse_args()
    if args.command == "solve":
        resolve_model_arguments(parser, args)
    result = asyncio.run(_run(args))
    print(json.dumps(result, ensure_ascii=True, indent=2))
    if args.command != "inspect" and result["status"] not in {"prepared", "scored"}:
        return 2 if result["status"] == "blocked" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
