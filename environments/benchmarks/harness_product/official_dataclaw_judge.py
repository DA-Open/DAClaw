"""Invoke the unmodified DataClaw OpenClaw judge and process scorer on sealed execution transcripts."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import native_data_components as components
from .official_dataclawbench import CASES


def stage(bank, target, *, cases=CASES):
    with components._checked_archive(bank, "dataclawbench") as archive:
        for path in ["dataclaw/__init__.py", "dataclaw/lib_tasks.py", "dataclaw/utils/__init__.py",
                     "dataclaw/utils/grading.py", "dataclaw/utils/process_grading.py",
                     "dataclaw/utils/docker_utils.py", "dataclaw/eval/__init__.py",
                     "dataclaw/eval/run_batch.py", "Dockerfile"]:
            (target / path).parent.mkdir(exist_ok=True, parents=True)
            (target / path).write_bytes(components._archive_member(archive, path))
        for key in cases:
            path = f"tasks/{key}.md"
            raw = components._archive_member(archive, path)
            ref, = re.findall(r"^gold_file:\s*(qa_gold/[a-z0-9_/]+\.json)\s*$", raw.decode(), re.M)
            for name in (path, "assets/" + ref):
                (target / name).parent.mkdir(exist_ok=True, parents=True)
                (target / name).write_bytes(components._archive_member(archive, name))


def bound_trace(run, key, *, require_complete=True):
    row = json.loads((run / "report.json").read_bytes())["items"][key]
    if not row.get("transcript_sha256") or not row.get("answer") or (require_complete and not row.get("complete_trace")):
        raise ValueError("No complete native trace; do not reconstruct missing turns")
    transcript = run / key / "chat.jsonl"
    if (row["id"] != key or not row["answer"]
            or row["transcript_sha256"] != sha256(transcript.read_bytes()).hexdigest()):
        raise ValueError("Transcript digest or task mismatch")
    return transcript, row["answer"]


def judge(engine, task, transcript, answer, dest, *, complete_trace):
    from dataclaw.utils.grading import _final_assistant_text

    if _final_assistant_text(transcript) != answer or not engine.parse_trajectory(transcript):
        raise ValueError("Missing final reply or trajectory")
    tag = "dara-judge-" + uuid4().hex
    gateway = None
    dest.mkdir()
    try:
        engine.start_container(tag)
        engine.onboard_openclaw(tag)
        gateway = engine.start_gateway(tag, dest / "gateway.log")
        grade = engine.grade_task(container_id=tag, task_id=task.task_id, task_prompt=task.prompt,
                                  expected_behavior=task.expected_behavior, grading_criteria=task.grading_criteria,
                                  llm_judge_rubric=task.llm_judge_rubric, agent_transcript_path=transcript,
                                  output_dir=dest, judge_model=engine.DEFAULT_JUDGE_MODEL)
        (dest / "score.json").write_text(json.dumps(grade.to_dict(), indent=2), encoding="utf-8")
        gold = engine._load_gold_process_data(task)
        process = (engine._run_process_grading(container_id=tag, task_id=task.task_id, transcript_path=transcript,
                                               gold_data=gold, outcome_score=grade.score, output_dir=dest)
                   if gold and complete_trace else None)
        return dict(grade=grade.to_dict(), process=process)
    finally:
        if gateway is not None:
            gateway.terminate()
            engine.close_proc_log(gateway)
        engine.remove_container(tag)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "judge"))
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    upstream_rows = json.loads((args.run / "report.json").read_bytes())["items"]
    with TemporaryDirectory(dir=args.out) as folder:
        root = Path(folder).resolve()
        stage(args.bank, root)
        sys.path.insert(0, str(root))
        from dataclaw.eval import run_batch as upstream
        from dataclaw.utils import docker_utils
        if not Path(upstream.__file__).resolve().is_relative_to(root):
            raise ValueError("Unexpected upstream module")
        loader = upstream.TaskLoader(root / "tasks")
        image = docker_utils.DOCKER_IMAGE
        available = False
        if shutil.which("docker"):
            try:
                available = subprocess.run(["docker", "image", "inspect", image], capture_output=True,
                                           timeout=30).returncode == 0
            except subprocess.TimeoutExpired:
                pass
        report = dict(action=args.action, image=image, image_available=available, items={},
                      judge_provider_ready=bool(upstream.OPENROUTER_API_KEY or
                                                (docker_utils.OPENCLAW_CUSTOM_API_KEY and
                                                 docker_utils.OPENCLAW_CUSTOM_BASE_URL)))
        for key in CASES:
            task = loader.load_task(root / f"tasks/{key}.md")
            item = dict(timeout=task.timeout_seconds, grading_inputs=bool(task.llm_judge_rubric),
                        process_annotations=bool(upstream._load_gold_process_data(task)))
            try:
                transcript, answer = bound_trace(args.run, key, require_complete=False)
            except ValueError as exc:
                item["blocked"] = str(exc)
            else:
                item["steps"] = len(upstream.parse_trajectory(transcript))
                item["process_eligible"] = bool(upstream_rows[key].get("complete_trace"))
                if args.action == "judge":
                    if not available or not report["judge_provider_ready"]:
                        raise ValueError("Missing DataClaw Docker image or judge provider")
                    item.update(judge(upstream, task, transcript, answer, args.out / key,
                                      complete_trace=item["process_eligible"]))
            report["items"][key] = item
            (args.out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(args.action, [r.get("blocked") for r in report["items"].values()])


if __name__ == "__main__":
    main()
