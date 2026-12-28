"""Check, list or run explicitly selected development cases on DaraOS."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from . import batch_action, batch_memory, gdpval, miulife, paper_deepseek, paper_penguin, personal_probes
from .document_judge import Judge, grade_persona
from .miulife_roles import RoleEndpoint, UPSTREAM_URL
from .personal_common import formal_model
from .personal_m2_persona_score import CODE_SHA
from .product import FORMAL_EFFORT, FORMAL_MODEL, digest, write_json

# Per task: solve (includes the simulated user), independent grading.
# Native conversation judgments can need seven groups of three votes.
# Reserve room for those votes without increasing the solver/user allowance.
CAPS = {"gdpval": (12, 7), "personamem-v3": (8, 6), "miulife": (30, 27)}
ROLE_KEYS = {"gdpval": ("DARA_EVAL_JUDGE_KEY",), "personamem-v3": ("DARA_EVAL_JUDGE_KEY",),
             "miulife": ("DARA_EVAL_MIULIFE_USER_KEY", "DARA_EVAL_MIULIFE_JUDGE_KEY")}
SOLVER = "OPENAI_OFFICIAL_KEY"


def keys(suite, shared, penguin=False, deepseek=False):
    if deepseek:
        return (paper_deepseek.KEY,)
    if penguin:
        return (paper_penguin.KEY,)
    return (SOLVER,) if shared else (SOLVER, *ROLE_KEYS[suite])


def inspect(root, suite, *, scan=False):
    if not root.is_dir() or root.resolve() != root:
        raise ValueError(f"missing or redirected dataset: {root}")
    if suite == "gdpval":
        import docx, openpyxl, pptx, pypdf, reportlab  # noqa: F401

        tasks = gdpval.rows(root)
        info = dict(total=len(tasks), references=gdpval.verify_sources(root, tasks),
                    revision=gdpval.REVISION, projected=True)
        if not scan:
            return info, list(tasks)
        info["blocked"] = {}
        ids = []
        for case, row in tasks.items():
            try:
                files = gdpval.inputs(root, row)
                if len(gdpval.public_task(row, files)) > 7950:
                    raise ValueError("oversize prompt")
            except ValueError as exc:
                info["blocked"][case] = str(exc)
            else:
                ids.append(case)
        info["readable"] = len(ids)
        return info, ids
    if suite == "miulife":
        node = os.environ.get("DARA_EVAL_NODE") or shutil.which("node")
        if not node:
            raise ValueError("Node.js 24 required")
        version = subprocess.check_output([node, "--version"], text=True, timeout=10).strip()
        if not version.startswith("v24."):
            raise ValueError("use the tested Node.js 24 runtime via DARA_EVAL_NODE")
        batch = batch_action.discover(suite, root)
        info = dict(node=version, archive=miulife.ARCHIVE)
    else:
        if digest((root / "official-code.zip").read_bytes()) != CODE_SHA:
            raise ValueError("wrong PersonaMem-v3 evaluator")
        hashes = {}
        for path in sorted((root / "backend").glob("*/*.json")):
            if path.resolve() != path:
                raise ValueError("redirected PersonaMem-v3 input")
            hashes[path.relative_to(root).as_posix()] = digest(path.read_bytes())
        pin = digest(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode())
        if pin != "390a5af91ef9bb1607c366451811887e67d2d587aa7dafd2938a1411ccc5036c":
            raise ValueError("expected the 800 pinned PersonaMem-v3 backend JSON files")
        batch = batch_memory.discover(suite, root)
        info = dict(backend_sha256=pin, archive=CODE_SHA, text_only=True)
    if not batch.ids:
        raise ValueError(batch.reason or "empty task index")
    return {**info, "indexed": len(batch.ids), "total": batch.total}, list(batch.ids)


def doctor(bank, suites, shared, *, scan=False, listing=False, penguin=False, deepseek=False):
    reports = {}
    for suite in suites:
        missing = [k for k in keys(suite, shared, penguin, deepseek) if not os.getenv(k, "").strip()]
        report = dict(missing_keys=missing, local_ready=False, service_tested=False)
        try:
            info, ids = inspect(bank / "official" / suite, suite, scan=scan)
            report.update(info, local_ready=True)
            if listing:
                report["ids"] = ids
        except (OSError, ValueError, ImportError, subprocess.SubprocessError, RuntimeError) as exc:
            report["error"] = str(exc)
        reports[suite] = report
    if deepseek:
        return dict(python=sys.version.split()[0], solver=paper_deepseek.MODEL, effort=FORMAL_EFFORT,
                    suites=reports, endpoint=paper_deepseek.BASE, requested_release=paper_deepseek.RELEASE)
    return dict(python=sys.version.split()[0], solver=FORMAL_MODEL, effort=FORMAL_EFFORT, suites=reports,
                endpoint=paper_penguin.BASE if penguin else UPSTREAM_URL)


async def execute(root, suite, case, out, shared, solve_cap, grade_cap, judge_model, *, penguin=False, deepseek=False):
    endpoint = paper_deepseek.BASE if deepseek else paper_penguin.BASE if penguin else UPSTREAM_URL
    variant = paper_deepseek.VARIANT if deepseek else "upstream_default"
    solver, *roles = keys(suite, shared, penguin, deepseek)
    shared = shared or penguin or deepseek
    if shared:
        roles = [solver] * len(ROLE_KEYS[suite])
    report = dict(suite=suite, task=case, model=paper_deepseek.MODEL if deepseek else FORMAL_MODEL,
                  effort=FORMAL_EFFORT, endpoint=endpoint,
                  solve_cap=solve_cap, total_cap=solve_cap + grade_cap, shared_account=shared,
                  judge_model=judge_model if suite != "miulife" else miulife.ROLE_MODELS[variant],
                  status="incomplete", leaderboard=False, score=None)
    if deepseek:
        report["requested_release"] = paper_deepseek.RELEASE
        # The solver sends a rolling alias. Never infer a pinned build from the requested name.
        report["release_verified"] = False
        report["solver_response"] = "dialogue_tools" if suite == "personamem-v3" else "workspace_submit"
        if suite == "gdpval":
            report["judge_max_tokens"] = paper_deepseek.GDPVAL_JUDGE_MAX_TOKENS
    report["judge_reserve" if suite == "miulife" else "judge_cap"] = grade_cap
    out.mkdir(parents=True, exist_ok=False)
    run, grade = out / "solve", out / "grade"
    write_json(out / "result.json", report)
    try:
        if suite == "miulife":
            archive = root / "source.zip"
            user = RoleEndpoint(endpoint, os.environ[roles[0]])
            result = await miulife.run_variant(archive, run, int(case), solve_cap + grade_cap,
                                               variant=variant, user=user, judge_reserve=grade_cap)
            report["calls"] = result["model_calls_by_role"]
            if result["status"] != "submitted":
                report["stop_reason"] = result.get("stop_reason", result["status"])
                return report
            report["status"] = "pending"
            verdict = await miulife.grade_submission(archive, run, int(case), variant=variant,
                                                      judge=RoleEndpoint(endpoint, os.environ[roles[1]]))
            report["calls"] = verdict["model_calls_by_role"]
            if not verdict["graded"]:
                report["stop_reason"] = verdict.get("stop_reason")
                return report
            score = dict(native_score=verdict["native_score"], passed=verdict["passed"])
        else:
            if suite == "gdpval":
                task = gdpval.rows(root)[case]
                async with formal_model(solve_cap, workspace_actions=True) as model:
                    result = await gdpval.solve(task, root, run, model, recover_actions=deepseek)
                calls = len(model.calls)
            else:
                result = await personal_probes.run_probe(suite, root.parent, run, case=case,
                                                         formal=True, max_calls=solve_cap, grade_after=False, grounded=True)
                calls = result["calls"]
            report["calls"] = dict(agent=calls, judge=0)
            if result["status"] not in ("delivered", "submitted"):
                if suite == "gdpval":
                    report["stop_reason"] = result["stop_reason"]
                else:
                    row = result["runs"][-1]
                    task = row.get("task", {})
                    report["stop_reason"] = (task.get("error") or {}).get("code") or row.get("error_type", "not_delivered")
                    report["failed_checks"] = [
                        ck["id"] for v in task.get("verification", ()) for ck in v["checks"] if ck["status"] == "failed"]
                return report
            report["status"] = "pending"
            grade.mkdir()
            key = os.environ[roles[0]]
            if suite == "gdpval":
                judge = Judge(key, grade, grade_cap, judge_model, penguin=penguin, deepseek=deepseek, gdpval=True)
                details = gdpval.grade(root, case, run, judge)
                write_json(grade / "votes.json", details.pop("votes"))
                score = details
            else:
                score = grade_persona(root, case, run, grade, key, judge_model, grade_cap,
                                      penguin=penguin, deepseek=deepseek)
        report.update(score=score, status="graded")
        return report
    except Exception as error:
        report["error_type"] = type(error).__name__
        raise
    finally:
        attempts = grade / "judge-attempts.txt"
        if attempts.exists():
            report["calls"]["judge"] = len(attempts.read_bytes().splitlines())
        write_json(out / "result.json", report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("check", "list", "run"))
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--suite", choices=tuple(CAPS))
    parser.add_argument("--case", action="append", help="exact ID; repeat for an explicit batch")
    parser.add_argument("--out", type=Path)
    provider = parser.add_mutually_exclusive_group()
    provider.add_argument("--deepseek", action="store_true", help="default for all roles: DeepSeek Flash low")
    provider.add_argument("--separate-official-keys", action="store_true", help="legacy OpenAI accounts")
    provider.add_argument("--shared-official-key", action="store_true")
    provider.add_argument("--penguin", action="store_true", help="all roles use Penguin gpt-6.2-sol low")
    parser.add_argument("--live", action="store_true", help="permit live model requests for run only")
    parser.add_argument("--solve-cap", type=int)
    parser.add_argument("--judge-cap", type=int, help="for MiuLife this reserves part of the shared total")
    parser.add_argument("--judge-model", help="GDPval and PersonaMem-v3 only, defaults to gpt-5.5")
    args = parser.parse_args()
    deepseek = not (args.shared_official_key or args.penguin or args.separate_official_keys)
    if deepseek and (args.judge_model or FORMAL_EFFORT != "low" or
                     os.getenv("DARA_EVAL_DESKTOP_MODEL", paper_deepseek.MODEL) != paper_deepseek.MODEL):
        parser.error("DeepSeek fixes all roles to deepseek-flash low")
    if args.penguin and ((FORMAL_MODEL, FORMAL_EFFORT) != (paper_penguin.MODEL, "low") or args.judge_model):
        parser.error("Penguin fixes all roles to gpt-6.2-sol low")
    bank = args.bank.resolve()
    if args.out and args.out.resolve().is_relative_to(bank):
        parser.error("output must be outside the bank")
    if args.phase != "run":
        if args.live or args.case:
            parser.error("--live and --case apply only to run")
        result = doctor(bank, [args.suite] if args.suite else CAPS, args.shared_official_key,
                        scan=True, listing=args.phase == "list", penguin=args.penguin, deepseek=deepseek)
        if args.out:
            args.out.mkdir(parents=True, exist_ok=False)
            write_json(args.out / "inventory.json", result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if all(row["local_ready"] for row in result["suites"].values()) else 2
    if not (args.live and args.suite and args.case and args.out):
        parser.error("run needs --live --suite --case --out")
    suite = args.suite
    if suite == "miulife" and args.judge_model:
        parser.error("MiuLife uses its pinned simulated user and judge")
    root = bank / "official" / suite
    required = keys(suite, args.shared_official_key, args.penguin, deepseek)
    if missing := [k for k in required if not os.getenv(k, "").strip()]:
        parser.error("missing credentials: " + ", ".join(missing))
    if os.getenv("DARA_EVAL_DESKTOP_RELAY") or os.getenv("OPENAI_BASE_URL"):
        parser.error("fixed profiles do not accept endpoint overrides")
    a, j = CAPS[suite]
    a = args.solve_cap if args.solve_cap is not None else a
    j = args.judge_cap if args.judge_cap is not None else j
    if (not 1 <= a <= 100 or not 1 <= j <= 100 or (suite == "personamem-v3" and a > 8)
            or (suite == "miulife" and (a < 4 or j < 3 or a + j > 100))):
        parser.error("invalid role budgets")
    _, ids = inspect(root, suite)
    if len(set(args.case)) != len(args.case) or not set(args.case) <= set(ids):
        parser.error("use distinct case IDs from list")
    if suite == "gdpval":
        tasks = gdpval.rows(root)
        for case in args.case:
            gdpval.inputs(root, tasks[case])
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    write_json(out / "plan.json", dict(suite=suite, cases=args.case, request_cap=(a + j) * len(args.case)))
    graded = 0
    judge = paper_deepseek.MODEL if deepseek else paper_penguin.MODEL if args.penguin else args.judge_model or "gpt-5.5"
    previous = os.environ.get("DARA_EVAL_FORMAL_KEY_ENV")
    os.environ["DARA_EVAL_FORMAL_KEY_ENV"] = required[0]
    try:
        for i, case in enumerate(args.case):
            result = asyncio.run(execute(root, suite, case, out / f"{i+1:04d}", args.shared_official_key,
                                         a, j, judge, penguin=args.penguin, deepseek=deepseek))
            print(json.dumps(result, ensure_ascii=False), flush=True)
            graded += result["status"] == "graded"
    finally:
        if previous is None:
            os.environ.pop("DARA_EVAL_FORMAL_KEY_ENV", None)
        else:
            os.environ["DARA_EVAL_FORMAL_KEY_ENV"] = previous
    return 0 if graded == len(args.case) else 2


if __name__ == "__main__":
    raise SystemExit(main())
