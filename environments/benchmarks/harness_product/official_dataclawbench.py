"""Full public DataClaw workspace, isolated one-shot Dara program, strict answer component."""
import argparse
import asyncio
import csv
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from . import native_data_components as components
from .official_data_sandbox import PYTHON, isolated
from .official_spider2 import solve

CASES = tuple(f"task_{i:03}_enterprise_industry_analysis_easy_easy{i-70:03}" for i in (78, 79, 80))


def prepare(bank, stage, *, cases=CASES):
    from .native_data import _read_input, inspect_cases

    tasks = {t.id: t for t in inspect_cases("dataclawbench", bank) if t.id in cases}
    prompts, sources, headers = {}, {}, {}
    with components._checked_archive(bank, "dataclawbench") as archive:
        for key in cases:
            task = tasks[key]
            md = components._archive_member(archive, f"tasks/{key}.md").decode("utf-8-sig")
            public = md.split("## Prompt", 1)[1].split("## Expected Behavior", 1)[0].strip()
            if public != task.prompt.strip() or task.missing or len(task.inputs) != 19:
                raise ValueError("Public task or workspace differs from source")
            manifest = json.loads(md.split("workspace_files:", 1)[1].split("\n---", 1)[0])
            mapping = {"assets/" + r["source"]: r["dest"] for r in manifest}
            if set(mapping) != {item.path.removeprefix("lfs/") for item in task.inputs}:
                raise ValueError("Unexpected workspace mapping")
            for item in task.inputs:
                name = mapping[item.path.removeprefix("lfs/")]
                if not re.fullmatch(r"database/(?:[a-z_]+/)?[a-z_]+\.(?:csv|json)", name):
                    raise ValueError("Non-data workspace member")
                if name in sources:
                    continue
                _, body = _read_input(bank, item)
                target = stage / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(body)
                sources[name] = sha256(body).hexdigest()
                if name.endswith(".csv"):
                    with target.open(encoding="utf-8-sig", newline="") as stream:
                        headers[name] = next(csv.reader(stream))
                else:
                    headers[name] = list(json.loads(body))
            if set(mapping.values()) != set(sources):
                raise ValueError("Unexpected differences between task workspaces")
            prompts[key] = (public + "\n\nReturn only a Python program in a code block. The program will be run once "
                            "with these files in the working directory. Print only the requested final answer. "
                            "Available files with CSV columns or JSON top-level keys:\n"
                            + json.dumps(headers, ensure_ascii=False))
    return prompts, sources


def strict_match(bank, key, output):
    with components._checked_archive(bank, "dataclawbench") as archive:
        task = components._archive_member(archive, "tasks/" + key + ".md").decode("utf-8-sig")
        ref, = re.findall(r"^gold_file:\s*(qa_gold/[a-z0-9_/]+\.json)\s*$", task, re.MULTILINE)
        expected = json.loads(components._archive_member(archive, "assets/" + ref))["answer"]
    return output.casefold().strip() == str(expected).casefold().strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "solve"))
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    bank, out = args.bank.resolve(), args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(dir=out) as tmp:
        root = Path(tmp)
        prompts, sources = prepare(bank, root)
        (out / "visible.json").write_text(json.dumps(prompts, indent=2, ensure_ascii=False), encoding="utf-8")
        if any(len(s) > 8000 for s in prompts.values()):
            raise ValueError("Prompt exceeds the product limit")
        if args.action == "check":
            answers = {CASES[0]: "import pathlib\nprint(sum(f.is_file() for f in pathlib.Path('database').rglob('*')))"}
        else:
            answers = asyncio.run(solve(prompts, out))
        details = {}
        report = dict(action=args.action, scope="program_execution_and_strict_match_only", expected=CASES,
                      official_judge=False, process_scored=False, workspace_sha256=sources, items=details)
        script = f"""cd /source
ulimit -f 8192
timeout 1200 {PYTHON} -B - >/tmp/answer 2>/tmp/error || {{ tail -c 1200 /tmp/error; exit 1; }}
head -c 8192 /tmp/answer"""
        empty = root / "empty"
        empty.mkdir()
        for key in CASES:
            if key not in answers:
                details[key] = {"submitted": False}
            else:
                program = components._code(answers[key], "python").encode()
                try:
                    answer = isolated(root, empty, script, seconds=1250, payload=program).strip()
                    if args.action == "check" and answer != "19":
                        raise ValueError("Incomplete public workspace in container")
                    details[key] = dict(answer=answer, strict_match=strict_match(bank, key, answer))
                except (RuntimeError, subprocess.SubprocessError) as error:
                    details[key] = dict(execution_error=str(error)[:1200], strict_match=None)
            (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(len(sources), {key: d.get("strict_match") for key, d in details.items()})


if __name__ == "__main__":
    main()
