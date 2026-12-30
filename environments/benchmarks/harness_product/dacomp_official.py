"""DAComp-DA English. Keep solving, grading and historical replay in separate invocations."""
import argparse
import asyncio
import csv
from hashlib import file_digest, sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from zipfile import ZipFile

from . import paper_deepseek
from .inputs import MAX_INPUT, Unsupported, normalize

SUITE = "dacomp-da"
REV = "027ccaf20f0d3743d9291fd575d9bc785a5fe3db"
ZIP_SHA = "9a14e695d6b9b531f50b7b16e1ced09449abae4dcfbb86f50299b8b4db0f6ebb"
QUESTIONS_SHA = "b72f83972a8b2e08ed5da0d9fa33826002dcf6dd11e5e47b8f739b823d31043f"
HF = "https://huggingface.co/datasets/DAComp/dacomp-da/resolve/2cc22149cdfe16cec41851ccae791c2d2c873bb3/"
PREFIX = f"DAComp-{REV}/dacomp-da/evaluation_suite/"
DIMENSIONS = ("completeness", "accuracy", "conclusiveness", "readability",
              "professionalism", "visualization", "total")


def read(path):
    return json.loads(path.read_bytes())


def save(path, obj):
    with path.open("x", encoding="utf8") as stream:
        json.dump(obj, stream, indent=2, ensure_ascii=False, allow_nan=False)


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def questions(bank):
    raw = (bank / "dacomp-da.jsonl").read_bytes()
    if sha256(raw).hexdigest() != QUESTIONS_SHA:
        raise ValueError("unexpected English question bank")
    return {q["instance_id"]: q["instruction"] for q in map(json.loads, raw.splitlines())}


def prepare(bank, uid, question, *, large_sqlite=False):
    from .dacomp_snapshot import LARGE_SOURCES, SnapshotCase, _check

    if not re.fullmatch(r"dacomp-\d{3}", uid):
        raise ValueError("invalid DAComp case")
    path = bank / uid / f"{uid}.sqlite"
    if path.is_symlink() or path.parent.is_symlink() or path.parent.resolve().parent != bank.resolve():
        raise ValueError("unexpected source directory")
    if uid in LARGE_SOURCES and path.stat().st_size != LARGE_SOURCES[uid][0]:
        raise Unsupported("unexpected pinned SQLite length")
    if path.stat().st_size > MAX_INPUT:
        if not large_sqlite:
            raise Unsupported("product upload limit")
        from .inputs import required_text
        receipt = read(path.with_suffix(".sqlite.receipt.json"))
        if LARGE_SOURCES.get(uid) != (receipt["size"], receipt["sha256"]):
            raise Unsupported("unknown oversized source fingerprint")
        case = SnapshotCase(SUITE, uid, required_text(question, "question"), source=path,
                            size=receipt["size"], sha=receipt["sha256"])
        _check(case)
    else:
        case = normalize(SUITE, {"task_id": uid, "question": question, "files": [path.name]}, path.parent.resolve())
    receipt = read(path.with_suffix(".sqlite.receipt.json"))
    source = case.fingerprint()[1][0]
    if (receipt["url"] != HF + uid + "/" + path.name or source["sha256"] != receipt["sha256"]
            or source["bytes"] != receipt["size"]):
        raise ValueError("unbound source")
    return case


def inventory(bank, rows, *, large_sqlite=False):
    from .native_data_dacomp061 import inspect

    result = {}
    for uid, question in rows.items():
        path = bank / uid / f"{uid}.sqlite"
        if uid == "dacomp-061" and not path.exists():
            result[uid] = {"status": "incomplete_source", **inspect(path.parent)}
            continue
        try:
            case = prepare(bank, uid, question, large_sqlite=large_sqlite)
            if large_sqlite and path.stat().st_size > MAX_INPUT:
                from .dacomp_snapshot import convert
                receipt = convert(case)[1]
                result[uid] = {"status": "snapshot_verified", **receipt}
                continue
        except (OSError, ValueError, KeyError) as exc:
            result[uid] = {"status": str(exc) if isinstance(exc, Unsupported) else type(exc).__name__}
        else:
            result[uid] = {"status": "admitted"}
    return result


def images(report):
    refs = re.findall(r"!\[[^\]]*\]\(([^)]+)\)", report)
    if ("![" in re.sub(r"!\[[^\]]*\]\(([^)]+)\)", "", report)
            or re.search(r"<img\b", report, re.I)
            or any(not re.fullmatch(r"[\w-][\w .-]*\.png", ref, re.I) for ref in refs)):
        raise ValueError("unsupported or unsafe image reference")
    return set(refs)


def files(folder):
    if folder.is_symlink() or any(not p.is_file() or p.is_symlink() for p in folder.iterdir()):
        raise ValueError("unsafe submission")
    return {p.name: digest(p) for p in folder.iterdir()}


def verify_run(case, trial):
    from .dacomp_snapshot import SnapshotCase

    run = read(trial / "run.json")
    if (run.get("suite") != SUITE or run.get("case") != case.id or run.get("status") != "delivered"
            or (run["input_sha256"], run["sources"]) != case.fingerprint()
            or not run["tasks"] or run["tasks"][-1]["status"] != "succeeded"
            or not run["model_inputs"] or any(c["blocked_fixture_label"] for c in run["model_inputs"])
            or (trial / "product").is_symlink() or (trial / "product/report.md").is_symlink()
            or run["report"]["sha256"] != digest(trial / "product/report.md")):
        raise ValueError("unverified product delivery")
    public = trial / "product/public-report.md"
    if "public_report" in run or public.exists() or public.is_symlink():
        from .dacomp_trajectory import public_report

        message = trial / "product/answer.txt"
        receipt = run["receipt"]
        if (receipt["status"] != "succeeded" or receipt["id"] != run["link"]["reply_id"]
                or message.is_symlink() or receipt["visible_answer"]["sha256"] != digest(message)):
            raise ValueError("unbound product message")
        body, record = public_report(trial / "product", run, run["tasks"][-1])
        if (run.get("public_report") != record or public.is_symlink() or not public.is_file()
                or public.read_bytes() != body):
            raise ValueError("unbound public report")
    if isinstance(case, SnapshotCase):
        receipt = trial / "product/snapshot.json"
        meta = read(receipt)
        if (digest(receipt) != run.get("snapshot_sha256") or meta["all_values_equal"] is not True
                or meta["source"] != case.fingerprint()[1][0]
                or run.get("connected_snapshot") != dict(sha256=meta["sha256"], bytes=meta["bytes"],
                                                         tables=sorted(meta["tables"]))):
            raise ValueError("unbound database snapshot")
    request_path = trial / "product/solver-request.json"
    if request_path.is_symlink():
        raise ValueError("unbound DAComp solver request")
    if request_path.exists() or "solver_request_sha256" in run:
        from .dacomp_trajectory import DELIVERY_NOTE, FIGURE_NOTE, solver_request

        request = read(request_path)
        if not isinstance(request, dict) or run.get("solver_request_sha256") != digest(request_path):
            raise ValueError("unbound DAComp solver request")
        if "mode" in request:
            if request != solver_request(case, request["mode"]):
                raise ValueError("unbound DAComp solver request")
            figure = request["mode"] == "figure"
            if not figure and "chart_export" in run:
                raise ValueError("unbound DAComp solver request")
        else:
            # Read existing seals without treating the old appended text as a new request.
            from dataclasses import replace

            note = request.get("dara_instruction")
            if note not in (DELIVERY_NOTE, FIGURE_NOTE):
                raise ValueError("unbound DAComp solver request")
            expected = replace(case, question=case.question + "\n\n" + note)
            if request != dict(official_question=case.question, dara_instruction=note,
                               submitted_text=expected.message(), solver_input_sha256=expected.fingerprint()[0]):
                raise ValueError("unbound DAComp solver request")
            figure = note == FIGURE_NOTE
        if figure or "mode" in request:
            from .dacomp_figure import check_export
            check_export(run, trial / "product", images((trial / "product/report.md").read_text(encoding="utf8")))
    return run


def _submission_report(trial, run):
    # Earlier runs were sealed with the raw file and a universal-newline trajectory.
    # Replaying one must never apply a new presentation policy retroactively.
    key = "public_report" if "public_report" in run else "report"
    path = trial / "product" / ("public-report.md" if key == "public_report" else "report.md")
    text = path.read_bytes().decode("utf8") if key == "public_report" else path.read_text(encoding="utf8")
    return path, text, run[key]["sha256"]


def export(case, trial):
    run = verify_run(case, trial)
    uid = case.id
    folder = trial / "submission" / uid
    folder.mkdir(parents=True, exist_ok=False)
    report, text, _ = _submission_report(trial, run)
    refs = images(text)
    for ref in refs:
        source = trial / "product" / ref
        if source.is_symlink() or not source.is_file() or not source.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("missing or invalid product PNG")
        shutil.copyfile(source, folder / ref)
    shutil.copyfile(report, folder / f"{uid}.md")
    history = run["trajectory"]
    if not history or not any(action.get("sql") and action.get("query_ref") for action in history):
        raise ValueError("missing DAComp query trajectory")
    # In the English release the rubric reads the trajectory in preference
    # to the answer. The final assistant action must include the real report.
    save(folder / f"{uid}-traj.txt", [*history, {"role": "assistant", "content": text}])
    save(folder.parent / f"{uid}.receipt.json", dict(case_id=uid, figures=sorted(refs),
         files=files(folder), run_sha256=digest(trial / "run.json")))


def sealed(case, trial):
    run = verify_run(case, trial)
    uid = case.id
    receipt = read(trial / "submission" / f"{uid}.receipt.json")
    folder = trial / "submission" / uid
    if (receipt["case_id"] != uid or receipt["run_sha256"] != digest(trial / "run.json")
            or files(folder) != receipt["files"] or not (folder / f"{uid}-traj.txt").read_bytes().strip()):
        raise ValueError("submission digest mismatch")
    _, text, report_hash = _submission_report(trial, run)
    refs = images(text)
    trajectory = read(folder / f"{uid}-traj.txt")
    if (receipt["files"].get(f"{uid}.md") != report_hash
            or trajectory != [*run["trajectory"], {"role": "assistant", "content": text}]):
        raise ValueError("judge input differs from product actions or final report")
    if (sorted(refs) != receipt["figures"]
            or set(receipt["files"]) != refs | {f"{uid}.md", f"{uid}-traj.txt"}
            or any((trial / "product" / ref).is_symlink()
                   or digest(trial / "product" / ref) != receipt["files"][ref] for ref in refs)):
        raise ValueError("unbound image")
    return folder, refs


def stage(bank, out, uid, example=False):
    archive = bank / "pinned.zip"
    if digest(archive) != ZIP_SHA:
        raise ValueError("unexpected DAComp archive")
    with ZipFile(archive) as source:
        demo = f"agent_results/gpt-5-2025-08-07-test1/{uid}/"
        for name in source.namelist():
            if not name.startswith(PREFIX) or name.endswith("/"):
                continue
            rel = name[len(PREFIX):]
            if rel in ("llm_judge.py", "get_score.py") or rel.startswith(("core/", f"src/{uid}/")):
                target = out / "judge" / rel
            elif example and rel.startswith(demo):
                target = out / "submission" / uid / rel[len(demo):]
            else:
                continue
            if not target.resolve().is_relative_to(out.resolve()):
                raise ValueError("invalid archive member")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(source.read(name))


def summary(path, name):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        row, = csv.DictReader(stream)
    scores = {k: float(row[k]) for k in DIMENSIONS}
    if row["name"] != name or int(row["count"]) != 1 or not all(map(math.isfinite, scores.values())):
        raise ValueError("unexpected upstream aggregation")
    return scores


def judge(args, bank, case, out):
    uid = case.id
    example = args.phase == "probe"
    if example:
        if uid != "dacomp-006":
            raise ValueError("use upstream example dacomp-006")
    else:
        trial = args.trial.resolve()
        folder, refs = sealed(case, trial)
        if args.phase == "grade" and read(trial / "run.json").get("offline_fixture"):
            raise ValueError("an offline probe cannot be graded")
        shutil.copytree(folder, out / "submission" / uid)
        if files(out / "submission" / uid) != read(trial / "submission" / f"{uid}.receipt.json")["files"]:
            raise ValueError("copy changed")
    stage(bank, out, uid, example)
    (out / "scores").mkdir()
    if args.phase == "replay":
        graded = args.graded.resolve() if args.graded else trial
        if graded != trial:
            status = read(graded / "status.json")
            if (status.get("status") != "graded" or status["case"] != uid or status["revision"] != REV
                    or status["submission"] != files(folder) or status["run_sha256"] != digest(trial / "run.json")):
                raise ValueError("replay score belongs to another submission")
        source, = (graded / "scores").glob("submission__*.csv")
        shutil.copyfile(source, out / "scores" / source.name)
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update(TEMP=str(out), TMP=str(out))
    if args.phase == "grade":
        env[paper_deepseek.KEY] = os.environ[paper_deepseek.KEY]
    child = Path(__file__).with_name("dacomp_judge.py")
    cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(child), args.phase, uid,
           str(args.judge_lib.resolve()) if args.judge_lib else "",
           paper_deepseek.MODEL, paper_deepseek.BASE, paper_deepseek.RELEASE]
    with (out / "native.log").open("xb") as log:
        subprocess.run(cmd, cwd=out / "judge", env=env, timeout=750, check=True, stdout=log, stderr=log)
    details = read(out / "channels.json")
    if not example and bool(refs) != bool(details["images"]):
        raise ValueError("upstream did not receive the submitted image channel")
    if example:
        return {"status": "fixture_only", **details}
    if refs:
        visual = details.get("visual_inputs") or {}
        if set(visual.get("candidate_sha256", [])) != {digest(folder / ref) for ref in refs}:
            raise ValueError("wrong image in visual input")
        if args.phase == "replay" and read(graded / "status.json").get("visual_inputs") != visual:
            raise ValueError("visual replay differs from the graded input")
    if args.phase == "visual-inputs":
        return {"status": "visual_inputs_only", "submission": files(folder),
                "run_sha256": digest(trial / "run.json"), **details}
    score, = (out / "scores").glob("submission__*.csv")
    scores = summary(out / "scores/overall_results.csv", score.name)
    if args.phase == "replay" and scores != summary(graded / "scores/overall_results.csv", score.name):
        raise ValueError("replay disagrees with stored scores")
    return {"status": "historical_replay" if args.phase == "replay" else "graded",
            "submission": files(folder), "run_sha256": digest(trial / "run.json"),
            "scores": scores, **details}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("inspect", "solve", "grade", "replay", "probe", "visual-inputs"))
    parser.add_argument("--large-sqlite", action="store_true",
                        help="use a separately verified read-only snapshot for oversized pinned inputs")
    parser.add_argument("--data", type=Path, required=True, help="official/ directory")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case")
    parser.add_argument("--trial", type=Path, help="sealed solve output for grade, replay or visual-inputs")
    parser.add_argument("--graded", type=Path, help="separate grade directory for replay")
    parser.add_argument("--judge-lib", type=Path, help="optional directory with loguru and tenacity")
    parser.add_argument("--deepseek", action="store_true", help="enable billable solve or grade")
    parser.add_argument("--extended-budget", action="store_true",
                        help="Dara solve only: 20 calls, 24 tools, 240000 total tokens, 600 seconds")
    parser.add_argument("--delivery-reminder", action="store_true", help="log and append a solver-only delivery note")
    parser.add_argument("--chart-png", action="store_true",
                        help="with --delivery-reminder, export the selected verified chart using offline Chromium")
    parser.add_argument("--extended-analysis", action="store_true",
                        help="allow up to 8192 tokens in the DeepSeek draft stage within the same total budget")
    args = parser.parse_args()
    if args.deepseek != (args.phase in ("solve", "grade")):
        parser.error("--deepseek is required only for solve and grade")
    if (args.phase in ("replay", "grade", "visual-inputs")) != bool(args.trial):
        parser.error("--trial is required only for replay, grade and visual-inputs")
    if args.graded and args.phase != "replay":
        parser.error("--graded applies only to replay")
    if args.extended_budget and args.phase != "solve":
        parser.error("--extended-budget applies only to solve")
    if args.extended_analysis and args.phase != "solve":
        parser.error("--extended-analysis applies only to solve")
    if args.delivery_reminder and args.phase != "solve":
        parser.error("--delivery-reminder applies only to solve")
    if args.chart_png and not args.delivery_reminder:
        parser.error("--chart-png requires --delivery-reminder during solve")
    bank = args.data.resolve() / SUITE
    rows = questions(bank)
    if args.phase != "inspect" and args.case not in rows:
        parser.error("choose a public --case")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    status = dict(phase=args.phase, suite=SUITE, case=args.case, revision=REV, status="interrupted")
    try:
        if args.phase == "inspect":
            status.update(status="inspected", tasks=inventory(bank, rows, large_sqlite=args.large_sqlite))
        else:
            case = prepare(bank, args.case, rows[args.case], large_sqlite=args.large_sqlite)
            if args.phase == "solve":
                from .dacomp_trajectory import DACompCase, DACompDeliveryCase, DACompFigureCase
                from .product import run_case, selected_model

                if selected_model() != paper_deepseek.MODEL or not os.getenv(paper_deepseek.KEY, "").strip():
                    raise ValueError("DeepSeek profile required")
                save(out / "visible.json", {"question": case.message(), "files": case.fingerprint()[1]})
                calls, tokens, seconds = (20, 240000, 600) if args.extended_budget else (12, 96000, 360)
                runner = DACompDeliveryCase if args.delivery_reminder else DACompCase
                result = asyncio.run(run_case(case, out / "product", max_calls=calls, retries=0, url=None,
                                             model_name=paper_deepseek.MODEL, formal_gpt=True,
                                             token_budget=tokens, time_budget=seconds,
                                             extended_analysis=args.extended_analysis,
                                             case_cls=DACompFigureCase if args.chart_png else runner))
                if (out / "product/snapshot.json").exists():
                    result["snapshot_sha256"] = digest(out / "product/snapshot.json")
                if args.delivery_reminder:
                    result["solver_request_sha256"] = digest(out / "product/solver-request.json")
                result.update(suite=SUITE, case=case.id, denominator=1)
                save(out / "run.json", result)
                if result["status"] == "delivered":
                    export(case, out)
                status.update(status=result["status"], calls=result["adapter_calls"])
            else:
                status.update(judge(args, bank, case, out))
    except Exception as exc:
        status.update(status="blocked", error=type(exc).__name__)
        raise
    finally:
        save(out / "status.json", status)
    print(json.dumps({k: v for k, v in status.items() if k != "tasks"}))


if __name__ == "__main__":
    main()
