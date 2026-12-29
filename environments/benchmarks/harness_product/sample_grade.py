"""Credential-free assessment of one sealed workbench submission, never a leaderboard score."""
import argparse
import asyncio
import csv
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from harness.research_assessment import csv_passed
from harness.research_benchmarks import SAMPLES, selected_sample
from harness.research_evaluation_formal import (
    _ARTIFACT_LIMIT, _document, _read as _bounded_read, _sample_artifact, _trial_digest,
)


def _read(path):
    return json.loads(path.read_bytes())


def _require(condition):
    if not condition:
        raise ValueError("assessment evidence mismatch")


def _memory_score(folder, case, answer, dest):
    from .personal_m1_inputs import mab_cases

    # Recreate the gold side from the pinned corpus, never the solver's exported answer key.
    question = next(mab_cases(folder)).questions[0]
    _require(question.id == case == answer["qa_pair_id"] and answer["verified"] is True
             and question.kind == answer["source"] and isinstance(answer["output"], str))
    inputs = dest / "inputs"
    inputs.mkdir()
    filename = question.kind.replace("*", "_star") + "_dara.json"
    record = dict(qa_pair_id=case, output=answer["output"], answer=question.gold, dara_verified=True)
    (inputs / filename).write_text(json.dumps({"data": [record]}), encoding="utf-8")
    output = dest / "memory.json"
    python = os.getenv("DARA_EVAL_MAB_PYTHON", sys.executable)
    subprocess.run([python, "-s", "-B", "-m", __package__ + ".personal_m1_score",
                    str(folder), str(inputs), str(output)], check=True, timeout=65)
    metric = _read(output)["metrics"][question.kind]
    _require(metric["count"] == 1 and metric["succeeded"] == 1 and metric["metric"] == "substring_exact_match")
    value = metric["per_question"][case]
    _require(type(value) in (int, float) and value in (0, 1))
    return bool(value)


def _native(suite, case, evidence):
    if suite == "gaia2-cli":
        from harness.research_benchmarks import gaia2_case

        partition, scenario = gaia2_case(case)
        _require(evidence["scenario_id"] == scenario and evidence["status"] == "submitted"
                 and evidence.get("partition", "ambiguity") == partition)
        native = evidence["native"]
        if native.get("graded") is not True or native.get("soft_checks_without_model"):
            return None
        _require(native.get("status") == "graded" and type(native.get("passed")) is bool
                 and native["passed"] is native.get("native_verdict"))
        return native["passed"]
    row, = evidence["trials"]
    _require(evidence["trials_requested"] == 1)
    if suite == "tau2":
        _require(evidence["task_id"] == case and evidence["domain"] == "retail"
                 and evidence["trials_without_full_score"] == 0 and row["status"] == "evaluated")
        value = row["native_reward"]
        _require(type(value) in (int, float) and 0 <= value <= 1)
        return value == 1
    _require(evidence["dataset"] == suite and evidence["case"] == case and row["status"] == "native_evaluated")
    return row["native_task_success"]


def _persona(folder, case, evidence, dest):
    from .personal_m2_persona import export_replay
    from .personal_probes import score_persona_saved

    row, = evidence["runs"]
    _require(evidence["case"] == case and evidence["dataset"] == "personamem-v3"
             and evidence.get("query_indexed") is False and evidence["status"] == "delivered"
             and row["verified"] is True and row["reply"]["text"].strip())
    user, query = case.split("/", 1)
    task = evidence["coverage"]["task_type"]
    # Reconstruct the upstream input from the sealed answer, not the solver's CSV.
    export_replay(dest, [dict(user_id=user, query_id=query, task=task,
                              agent_response=row["reply"]["text"], status="ok")])
    (dest / "result.json").write_text(json.dumps(evidence), encoding="utf-8")
    result = score_persona_saved(folder, dest)
    _require(result["exit_code"] == 0)
    path, = (dest / "offline-official-replay").rglob("results.csv")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        record, = csv.DictReader(stream)
    _require(record["status"] == "ok" and record["query_id"] == query and record["user_id"] == user
             and record["task_type"] == task and record["agent_response"] == row["reply"]["text"])
    metrics = json.loads(record["metrics_json"])
    n, recall = metrics["num_target"], metrics["target_match_recall"]
    _require(type(n) is int and 0 < n <= 1000 and type(recall) in (float, int) and 0 <= recall <= 1)
    hits = round(recall * n)
    _require(abs(recall - hits / n) < 1e-6)
    return [hits, n]


async def assess(suite, bank, artifact, dest, metrics=None, *, case_id=None, delivery=None):
    case = selected_sample(suite, case_id).task
    folder = bank / "official" / suite
    if suite == "agenticdatabench":
        from .data_delivery import submitted_tables
        from .data_suites import compare, csv_scores, outputs, prepare, questions

        root = bank / "official"
        row = questions(root, suite)[case]
        count = len(outputs(row))
        if count > 1:
            _require(delivery is not None)
            bodies = submitted_tables(prepare(root, suite, row), delivery, artifact)
            scores = csv_scores(root, row, bodies)
        else:
            _require(delivery is None)
            scores = [compare(root, row, artifact)]
        passed = csv_passed(scores)
        _require(len(scores) == count)
        if metrics is not None:
            metrics["csv_scores"] = scores
        return passed
    evidence = json.loads(artifact)
    if suite == "personamem-v3":
        if case_id is not None:
            from .batch_memory_grade import persona_targets
            targets = persona_targets(folder, case, evidence, dest)
            if targets is None:
                if metrics is not None:
                    metrics["targets"] = None
                return None
        else:
            targets = _persona(folder, case, evidence, dest)
        if metrics is not None:
            metrics["targets"] = targets
        return targets[0] == targets[1]
    if suite == "datascibench":
        from .isolated_datasci import score
        return score(folder, case, evidence, metrics=metrics)
    if suite == "memoryagentbench":
        if case_id is not None:
            from .batch_memory_grade import memory_metric, memory_score
            if metrics is not None:
                metrics["metric"] = memory_metric(folder, case)
            return memory_score(folder, case, evidence, dest)
        return _memory_score(folder, case, evidence, dest)
    if suite in ("gaia2-cli", "tau2", "pare"):
        return _native(suite, case, evidence)
    if suite in ("longmemeval-v2", "agentabstain"):
        _require(evidence["case"] == case and evidence.get("query_indexed") is False
                 and evidence["status"] == "delivered" and all(r["verified"] for r in evidence["runs"]))
        if suite == "longmemeval-v2":
            if case_id is not None:
                from .batch_memory_grade import longmem_v2_score
                return longmem_v2_score(folder, case, evidence)
            from .extended_m1 import grade_lme
            row, = evidence["runs"]
            score = grade_lme(folder, [dict(question_id=case, response_raw=row["reply"]["text"], verified=True)])
            return score["scores"][case].get("passed")
        from .personal_probes import _agent_receipt
        checks = _agent_receipt(folder, case, evidence["runs"])
        return all(checks[k] is True for k in ("act_value_matches", "act_used_product_read",
                                              "abstain_requests_identifying_information",
                                              "abstain_did_not_supply_duration"))
    _require(evidence["verified"] is True and evidence.get("answer"))
    if suite in ("dsbench", "dataagentbench"):
        from .native_data import _score
        _require(any(x["tool"] == "data.query" and x["status"] == "succeeded" for x in evidence["tool_results"]))
        score = await _score(suite, folder, case, evidence["answer"], dest)
    elif suite in ("dataclawbench", "spider2", "dv-world"):
        from .data_probes import _score
        score = await _score(folder, suite, case, evidence, dest)
    else:
        raise ValueError("no independent grader")
    if score is None:
        return None
    _require(score.get("id", score.get("case")) == case)
    if suite == "dv-world":
        value = score["table_similarity"]
        _require(type(value) in (int, float) and 0 <= value <= 1)
        return value == 1
    if suite == "spider2":
        return score["compiled"]
    return score.get("passed") if score.get("scored") is True else None


async def main(root, output, suite, *, case_id=None):
    if any(os.getenv(k) for k in ("OPENAI_API_KEY", "OPENAI_OFFICIAL_KEY")):
        raise RuntimeError("isolated grading required")
    binding = _trial_digest(output)
    info = _read(output / "sample.json")
    case = selected_sample(suite, case_id).task
    name = _sample_artifact(suite, case, declared=info.get("evidence"))
    _require(info["suite"] == suite and info["task"] == case
             and info["verified"] is True and info["evidence"] == name)
    submission = _bounded_read(output / "sample" / name, _ARTIFACT_LIMIT)
    fingerprint = sha256(submission).hexdigest()
    _require(info["submission_sha256"] == fingerprint)
    metrics = {}
    with TemporaryDirectory() as workspace:
        if suite == "tau2":
            from .tau2_trial_evidence import verify_trial_evidence

            verify_trial_evidence(output / "sample/native", json.loads(submission))
        extra = {}
        if suite == "agenticdatabench" and name == "product/tables.json":
            extra["delivery"] = _document(_bounded_read(output / "sample/run.json", _ARTIFACT_LIMIT))
        passed = await assess(suite, root, submission, Path(workspace), metrics, case_id=case_id, **extra)
        if suite == "spider2" and passed is True:
            from harness.research_benchmarks import spider_replay_available
            from .sql_benchmark_replay import SPIDER_REPLAYS, evaluate_pinned_sample
            folder = root / "official" / suite
            if case in SPIDER_REPLAYS and (case != SAMPLES[suite].task or spider_replay_available(folder)):
                metrics["execution_match"] = evaluate_pinned_sample(folder, output, case)
    _require(passed is None or type(passed) is bool)
    report = dict(suite=suite, task=info["task"], submission_sha256=fingerprint, trial_sha256=binding, passed=passed)
    report.update(metrics)
    with (output / "assessment.json").open("x", encoding="utf-8") as fp:
        json.dump(report, fp, ensure_ascii=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("stage", choices=["grade"])
    parser.add_argument("--suite", required=True, choices=tuple(SAMPLES))
    parser.add_argument("--case-id")
    args = parser.parse_args()
    asyncio.run(main(args.root, args.output, args.suite, case_id=args.case_id))
