"""Run one server-selected sample, never a leaderboard submission."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from harness.research_benchmarks import PERSONAL, SAMPLES
from .product import FORMAL_MODEL, digest, formal_config, run_case, write_json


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
        data_suites.metric(row)
    out.mkdir()
    result = await run_case(case, out / "product", max_calls=spec.calls, retries=0, url=None,
                            model_name=FORMAL_MODEL, formal_gpt=True, token_budget=96000, time_budget=210)
    result.update(suite=suite, case=spec.task, denominator=1)
    write_json(out / "run.json", result)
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
    return sum(len(items) for items in audit["calls"].values()), complete, path


async def _miu(bank, out, spec):
    from . import miulife
    with TemporaryDirectory() as directory:
        work = Path(directory).resolve()
        sim = miulife.Simulator(bank / "official/miulife/source.zip", work, out, False)
        out.mkdir()
        try:
            result = await miulife.solve(sim, work, int(spec.task), spec.calls, agent_only=True)
        except (RuntimeError, ValueError):
            if not (out / "progress.json").is_file():
                raise
            return read(out / "progress.json")["model_calls"], False, "progress.json"
        write_json(out / "run.json", result)
        return result["model_calls"], result["status"] in ("agent_finished", "awaiting_simulator"), "run.json"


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
        row = min(candidates, key=lambda r: str(r["task_id"]))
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
                                 max_calls=spec.calls, grounded=True)
        return result["calls"], result["status"] == "delivered" and result["case"] == spec.task, "result.json"
    if suite == "gaia2-cli":
        from .gaia2_native_product import solve
        assets = bank / "official/gaia2-cli/filesystem-132e26376f5e963bb59f64bcccdd02188cb08dee"
        await solve(bank, out, "ambiguity", spec.task, Path(os.environ["DARA_EVAL_GAIA2_CLOCK"]),
                    assets if assets.is_dir() else None, os.environ["DARA_EVAL_GAIA2_PYTHON"], spec.calls)
        result = read(out / "run.json")
        return result["model_calls"], result["status"] == "submitted" and result["scenario_id"] == spec.task, "run.json"
    if suite in {"gaia", "datascibench"}:
        return await _text_only(suite, bank, out, spec)
    if suite in {"longmemeval", "memoryagentbench"}:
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
        result = await data_probes._run(args)
        return result["model_calls"], result["product_verified"] and result["id"] == spec.task, "product-evidence.json"
    if suite in {"dsbench", "dataagentbench"}:
        from . import native_data
        if suite == "dsbench" and spec.task == "00000034/question5":
            # Reviewed one visible sales sheet, its exact file digest and the public question.
            args.reviewed_inputs = True
            args.reviewed_digest = "855a4c3948ba3aa3b97dcabd3c859db4493dc4425dc68fb407bad6cf76a432c6"
        result = await native_data._run(args)
        ok = result.get("id") == spec.task and result.get("product_verified") and result.get("successful_data_query")
        return result.get("model_calls", 0), bool(ok), "product-evidence.json"
    raise ValueError("unsupported sample")


async def run(suite, bank, target):
    spec = SAMPLES[suite]
    if not spec.calls or spec.blocked:
        raise ValueError("no executable sample")
    formal_config().api_key()
    target.mkdir(mode=0o700, exist_ok=False)
    start = time.monotonic()
    calls, ok, artifact = await generate(suite, bank, target / "sample", spec)
    if type(calls) is not int or not 1 <= calls <= spec.calls:
        raise ValueError("invalid model request count")
    data = (target / "sample" / artifact).read_bytes() if ok else b""
    if ok and not data:
        raise ValueError("empty evidence")
    receipt = dict(suite=suite, task=spec.task, denominator=1, model=FORMAL_MODEL, reasoning_effort="low",
                   model_calls=calls, elapsed_seconds=round(time.monotonic()-start, 3),
                   verified=bool(ok), evidence=artifact, submission_sha256=digest(data) if ok else None)
    write_json(target / "sample.json", receipt)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("stage", choices=["solve"])
    parser.add_argument("--suite", choices=tuple(SAMPLES), required=True)
    parser.add_argument("--formal-gpt", action="store_true", required=True)
    arguments = parser.parse_args()
    asyncio.run(run(arguments.suite, arguments.root.resolve(strict=True), arguments.output.resolve()))
