"""Run one server-selected sample, never a leaderboard submission."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from harness.research_benchmarks import PERSONAL, SAMPLES, gaia2_case, selected_sample
from harness.research_evaluation_formal import miulife_submission_matches
from .product import FORMAL_MODEL, digest, formal_config, run_case, track_attempts, write_json
from .trial import run_metadata


def read(path):
    return json.loads(path.read_bytes())


def one(path):
    row, = path.read_bytes().splitlines()
    return json.loads(row)


async def _memory(suite, bank, out, spec):
    from .personal_cli import execute
    await execute(suite, "formal", bank / "official" / suite, out, limit=1,
                  question_cap=1 if suite == "memoryagentbench" else None)
    turn, = one(out / "product-cases.jsonl")["turns"]
    prediction = one(out / "hypotheses.jsonl")
    if turn["id"] != spec.task or prediction.get("question_id", prediction.get("qa_pair_id")) != spec.task:
        raise ValueError("wrong question")
    return len(turn["task"]["model_measurements"]), turn["verified"], "hypotheses.jsonl"


async def _report(suite, bank, out, spec):
    from . import data_suites
    root = bank / "official"
    row = data_suites.questions(root, suite)[spec.task]
    case = data_suites.prepare(root, suite, row)
    if suite == "agenticdatabench":
        data_suites.csv_metrics(row)
    out.mkdir()
    result = await run_case(case, out / "product", max_calls=spec.calls, retries=0, url=None,
                            model_name=FORMAL_MODEL, formal_gpt=True, token_budget=96000, time_budget=210)
    result.update(suite=suite, case=spec.task, denominator=1)
    write_json(out / "run.json", result)
    if case.csv_files:
        return result["adapter_calls"], result["status"] == "delivered", "product/tables.json"
    return result["adapter_calls"], result["status"] == "delivered", (
        "product/output.csv" if suite == "agenticdatabench" else "product/report.md")


async def _interactive(suite, bank, out, spec):
    from .interactive_generate import execute
    args = SimpleNamespace(dataset=suite, root=bank, out=out, case=spec.task, domain="retail", language="en",
                           repeat=1, max_calls=spec.calls, max_steps=20 if suite == "tau2" else 10,
                           native_python=Path(os.environ["DARA_EVAL_" + spec.runtime]))
    complete = await execute(args)
    audit = read(out / "audit.json")
    if audit["dataset"] != suite or audit["case"] != spec.task or audit["model"] != FORMAL_MODEL:
        raise ValueError("wrong simulator receipt")
    path = "native/tau2-text.json" if suite == "tau2" else "native/run.json"
    return sum(len(items) for items in audit["calls"].values()), complete and audit.get("product_worker") is True, path


async def _miu(bank, out, spec):
    from .miulife import run_variant
    from .miulife_roles import RoleEndpoint

    config = formal_config()
    result = await run_variant(
        bank / "official/miulife/source.zip", out, int(spec.task), spec.calls,
        variant="same_model_low", user=RoleEndpoint(config.base_url.rstrip("/"), config.api_key()),
    )
    calls = result["model_calls"]
    return calls, miulife_submission_matches(result, spec.task, calls), "run.json"


async def _text_only(suite, bank, out, spec):
    from harness.contracts import Limits
    from .data_probes import _ask, _prepare
    from .personal_common import formal_model
    folder = bank / "official" / suite
    if suite == "gaia":
        import pyarrow.parquet as pq
        table = pq.read_table(folder / "2023/validation/metadata.parquet",
                              columns=["task_id", "Question", "Level", "file_name"])
        candidates = [r for r in table.to_pylist() if str(r["Level"]) == "1" and not r["file_name"]]
        if not candidates:
            raise ValueError("no eligible text task")
        if spec is SAMPLES[suite]:
            row = min(candidates, key=lambda r: str(r["task_id"]))
        else:
            row, = (r for r in candidates if str(r["task_id"]) == spec.task)
        identity, question = row["task_id"], row["Question"]
    else:
        probe = _prepare(folder, suite, spec.task)
        if probe.blockers or probe.files:
            raise ValueError("text probe not available")
        identity, question = spec.task, probe.message
    if not isinstance(question, str) or not 0 < len(question.strip()) <= 8000:
        raise ValueError("invalid text task")
    out.mkdir()
    with TemporaryDirectory(dir=out) as temp:
        async with formal_model(spec.calls) as model:
            answer = await _ask(Path(temp).resolve(), model, question, Limits(max_model_calls=spec.calls))
    answer.update(question_sha256=digest(question.encode()), task_id=identity)
    write_json(out / "product-evidence.json", answer)
    ok = answer["verified"] and answer["reply_status"] == "succeeded" and bool(answer["answer"].strip())
    return len(answer["model_calls"]), ok, "product-evidence.json"


async def generate(suite, bank, out, spec):
    if suite in PERSONAL:
        from .personal_probes import run_probe
        name = "longmemeval-v2-small" if suite == "longmemeval-v2" else suite
        result = await run_probe(name, bank / "official", out, case=spec.task, formal=True,
                                 max_calls=spec.calls, grounded=True, grade_after=False)
        return result["calls"], result["status"] == "delivered" and result["case"] == spec.task, "result.json"
    if suite == "gaia2-cli":
        from .gaia2_native_product import solve
        assets = bank / "official/gaia2-cli/filesystem-132e26376f5e963bb59f64bcccdd02188cb08dee"
        partition, scenario = gaia2_case(spec.task)
        await solve(bank, out, partition, scenario, Path(os.environ["DARA_EVAL_GAIA2_CLOCK"]),
                    assets if assets.is_dir() else None, os.environ["DARA_EVAL_GAIA2_PYTHON"], spec.calls,
                    bind_public_comparisons=True)
        result = read(out / "run.json")
        verified = (result["status"] == "submitted" and result["scenario_id"] == scenario
                    and result.get("partition") == partition)
        return result["model_calls"], verified, "run.json"
    if suite in {"gaia", "datascibench"}:
        return await _text_only(suite, bank, out, spec)
    if suite in {"longmemeval", "memoryagentbench"}:
        if spec is not SAMPLES[suite]:
            from .batch_memory import generate_memory
            return await generate_memory(suite, bank, out, spec)
        return await _memory(suite, bank, out, spec)
    if suite in {"agenticdatabench", "dacomp-da"}:
        return await _report(suite, bank, out, spec)
    if suite in {"pare", "halo", "tau2"}:
        return await _interactive(suite, bank, out, spec)
    if suite == "miulife":
        return await _miu(bank, out, spec)
    args = SimpleNamespace(command="solve", dataset=suite, data=bank, output=out, task=[spec.task],
                           all_tasks=False, split="dev", case_id=spec.task, model=FORMAL_MODEL, model_url=None,
                           formal_gpt=True, reviewed_inputs=False, indicator_catalog=suite == "dataclawbench")
    if suite == "dabstep":
        from . import dabstep_live
        result = await dabstep_live._run(args)
        ok = (result["split"] == "public-dev" and result["selected"] == [spec.task]
              and result["product_verified_and_queried"] == 1)
        return result["model_calls"], ok, "case-" + spec.task + ".json"
    if suite in {"spider2", "bird-interact", "dataclawbench", "dv-world"}:
        from . import data_probes
        result = await data_probes._run(args, grade_after=False)
        return result["model_calls"], result["product_verified"] and result["id"] == spec.task, "product-evidence.json"
    if suite in {"dsbench", "dataagentbench"}:
        from . import native_data
        if suite == "dsbench":
            from .native_data_inputs import DS_REVIEWED_INPUTS

            if spec.task not in DS_REVIEWED_INPUTS:
                raise ValueError("DSBench task has no approved input review")
            args.reviewed_inputs = True
            args.reviewed_digest = DS_REVIEWED_INPUTS[spec.task]
        result = await native_data._run(args, grade_after=False)
        ok = result.get("id") == spec.task and result.get("product_verified") and result.get("successful_data_query")
        return result.get("model_calls", 0), bool(ok), "product-evidence.json"
    raise ValueError("unsupported sample")


def _failure_code(out, calls, limit):
    for file in ("run.json", "product-evidence.json", "progress.json", "native/run.json", "native/tau2-text.json"):
        if not (out / file).is_file():
            continue
        evidence = read(out / file)
        if not isinstance(evidence, dict):
            continue
        if evidence.get("stop_reason") in ("awaiting_simulator", "format_recovery_exhausted",
                                           "goals_pending", "dispatch_failed", "closed_without_submission",
                                           "shared_model_budget_exhausted", "unverified_worker_decision"):
            return evidence["stop_reason"]
        attempts = evidence.get("model_calls")
        if (isinstance(attempts, list) and attempts and isinstance(attempts[-1], dict)
                and attempts[-1].get("retryable_error") is True):
            return "model_error"
        if any("ModelError" in str(row.get("error", "")) for row in evidence.get("trials", [])
               if isinstance(row, dict)):
            return "model_error"
        for task in evidence.get("tasks") or [evidence.get("task")]:
            if not isinstance(task, dict):
                continue
            verdicts = task.get("verification") or []
            for verdict in [verdicts] if isinstance(verdicts, dict) else verdicts:
                for check in verdict.get("checks", []):
                    if check.get("status") == "failed" and check.get("id") in ("result_schema", "report_numbers"):
                        return check["id"]
            code = (task.get("error") or {}).get("code")
            if code in ("budget_exhausted", "verification_failed", "model_error"):
                return code
        if evidence.get("runner_error"):
            return "delivery_error"
    return "model_budget_exhausted" if calls == limit else None


async def run(suite, bank, target, *, case_id=None):
    spec = selected_sample(suite, case_id)
    if not spec.calls or spec.blocked:
        raise ValueError("no executable sample")
    formal_config().api_key()
    target.mkdir(mode=0o700, exist_ok=False)
    meta = run_metadata(suite, spec.task, spec.calls)
    write_json(target / "run.json", meta)
    run_digest = digest((target / "run.json").read_bytes())
    start = time.monotonic()
    with track_attempts(target):
        calls, ok, artifact = await generate(suite, bank, target / "sample", spec)
    if type(calls) is not int or not 1 <= calls <= spec.calls:
        raise ValueError("invalid model request count")
    out = target / "sample"
    data = (out / artifact).read_bytes() if ok else b""
    if ok and not data:
        raise ValueError("empty evidence")
    receipt = dict(suite=suite, task=spec.task, denominator=1, model=FORMAL_MODEL,
                   reasoning_effort=meta["reasoning_effort"], run_sha256=run_digest,
                   failure_code=None if ok else _failure_code(out, calls, spec.calls),
                   model_calls=calls, elapsed_seconds=round(time.monotonic()-start, 3),
                   verified=bool(ok), evidence=artifact, submission_sha256=digest(data) if ok else None)
    if ok and suite in {"agenticdatabench", "dacomp-da"} and (out / "run.json").is_file():
        # Anchor only the private archive digest. The declared submission stays unchanged.
        evidence = (read(out / "run.json").get("receipt") or {}).get("analysis_evidence")
        if evidence:
            receipt["analysis_evidence"] = evidence
    if suite in ("tau2", "pare", "halo"):
        audit = read(out / "audit.json")
        receipt["product_worker"] = bool(audit.get("worker_turns")) and audit.get("product_worker") is True
    write_json(target / "sample.json", receipt)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("stage", choices=["solve"])
    parser.add_argument("--suite", choices=tuple(SAMPLES), required=True)
    parser.add_argument("--case-id")
    parser.add_argument("--formal-gpt", action="store_true", required=True)
    arguments = parser.parse_args()
    asyncio.run(run(arguments.suite, arguments.root.resolve(strict=True), arguments.output.resolve(),
                    case_id=arguments.case_id))
