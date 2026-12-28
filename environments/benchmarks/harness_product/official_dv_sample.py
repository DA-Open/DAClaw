"""Pinned DV-Evolution Python sample. Online steps require an explicit action."""
import argparse
import asyncio
from base64 import b64decode
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from . import paper_deepseek as ds
from .official_data_sandbox import PYTHON, isolated
from .official_dv_visual import digest, image_turn, check_judge, grade_issue
from .official_dvworld import FILES, DV_ARCHIVE_SHA256, components

TASKS = ("dv-evol-001", "dv-evol-002", "dv-evol-003")
INDEX = "3a2f7dcfbd1f8e670f85fcf5e7913fc24f4af597bee1d9fc7f2ecb7ee37d2d61"
ASSETS = "497cbf31f2c7236b035084179dc4be825a6a411bd46e12e10f91d1ae4d10ebec"
AGENT = "dv-evolution/dvworld-agent-evolution/"
RUNTIME = r"""
import base64, json
from pathlib import Path
from dvworld_agent_fcmode.envs.spider_agent import Spider_Agent_Env
from dvworld_agent_fcmode.agent.action import LoadImage, Python, Terminate
from dvworld_agent_fcmode.agent.prompts import DV_EVOL_PROMPT
from official_dv_observation import read_figure
cfg = json.loads(Path('/source/task.json').read_bytes())
cfg["config"] = [{"type":"copy_all_subfiles", "parameters":{"dirs":["/source/public"]}}]
env = Spider_Agent_Env({"init_args":{"work_dir":"/workspace","language":"en"}},cfg,'/tmp/cache','/tmp/workspace')
out = read_figure(env.step, LoadImage, Python)
header, finished = env.step(Python(filepath='inspect_columns.py',
    code="import csv\nwith open('data_new.csv', encoding='utf-8-sig') as f: print(next(csv.reader(f)))"))
assert not finished
out['steps'] = len(out['observations']) + 1
if not Path('/source/answer.txt').exists():
    out['header'] = header
    out['prompt'] = DV_EVOL_PROMPT["python"].format(work_dir='/workspace',max_steps=60,task=cfg['instruction'])
else:
    del out["image"]
    action = Python.parse_action_from_text(Path('/source/answer.txt').read_text())
    out["parsed"] = bool(action and action.code)
    if out["parsed"]:
        out["observation"], _ = env.step(action)
        out["program"] = action.code
        _, out["finished"] = env.step(Terminate())
        out["steps"] += 2
        assert out["steps"] <= 60
    out['files'] = {}
    for name in ('result.png','result.csv'):
        p = Path('/tmp/workspace') / name
        if p.is_file() and not p.is_symlink() and 0 < p.stat().st_size <= 16*1024*1024:
            out['files'][name] = base64.b64encode(p.read_bytes()).decode()
print('DV_NATIVE_RESULT:' + json.dumps(out))
"""
SHELL = f"""export PATH=/opt/harness/.venv/bin:$PATH
export PYTHONPATH=/tmp/agent:/deps
export MPLBACKEND=Agg
ulimit -f 32768
{PYTHON} -m zipfile -e /source/agent.zip /tmp/agent
{PYTHON} /source/bridge.py"""


def save(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)


def pinned(base):
    manifest = (base / "dv-evolution.jsonl").read_bytes()
    assets = (base / "asset-sha256.json").read_bytes()
    if (digest(manifest), digest(assets), digest((base / "bank/source.zip").read_bytes())) != (
            INDEX, ASSETS, DV_ARCHIVE_SHA256):
        raise ValueError("Pinned DV-Evolution release changed")
    rows = [json.loads(line) for line in manifest.splitlines()]
    ids = [row["instance_id"] for row in rows]
    if tuple(ids[:3]) != TASKS or len(ids) != len(set(ids)):
        raise ValueError("Invalid manifest order")
    for rel, sha in json.loads(assets).items():
        path = base / "bank/hf" / rel
        if path.is_symlink() or digest(path.read_bytes()) != sha:
            raise ValueError("DV-Evolution asset changed")
    return rows


def stage_workspace(base, task, folder):
    case = task["instance_id"]
    public = folder / "public"
    public.mkdir()
    for name in FILES:
        shutil.copyfile(base / "bank/hf/DV-Evol/tasks" / case / name, public / name)
    if (public / "task.md").read_text(encoding="utf-8-sig").strip() != task["instruction"].strip():
        raise ValueError("Task sheet and instruction differ")
    save(folder / "task.json", task)
    with ZipFile(base / "bank/source.zip") as z, ZipFile(folder / "agent.zip", "w") as agent:
        for name in z.namelist():
            if AGENT + "dvworld_agent_fcmode/" in name and name.endswith(".py"):
                agent.writestr(name.split(AGENT)[-1], z.read(name))
    shutil.copyfile(Path(__file__).with_name("official_dv_observation.py"), folder / "official_dv_observation.py")


def native(base, task, answer=None, *, scratch=None):
    case = task["instance_id"]
    with TemporaryDirectory(dir=scratch) as tmp:
        folder = Path(tmp)
        stage_workspace(base, task, folder)
        (folder / "bridge.py").write_text(RUNTIME, encoding="utf-8")
        if answer is not None:
            (folder / "answer.txt").write_text(answer, encoding="utf-8")
        raw = isolated(folder, base / "linux311", SHELL, seconds=410)
    result = json.loads(raw.split("DV_NATIVE_RESULT:", 1)[1].splitlines()[0])
    if answer is None:
        image = b64decode(result["image"], validate=True)
        if image != (base / "bank/hf/DV-Evol/tasks" / case / "fig.png").read_bytes():
            raise ValueError("Unexpected tool image")
        result["image_sha256"] = digest(image)
        if not result["header"].startswith("["):
            raise ValueError("CSV header probe failed")
        pages = len(result["observations"]) - 1
        result["message"] = (result["prompt"] + "\nDara workspace actions already completed in order:\n"
            '1. load_image(image_path="fig.png") inspected the attached reference image.\n'
            + (f"Next, {pages} Python actions read the remaining image data.\n" if pages else "")
            + f'{result["steps"]}. The header of data_new.csv in the working directory is ' + result["header"] +
            "\nSubmit one standalone Python code block. Dara will execute the Python action in this "
            "workspace and call finish. There is one generation turn.")
    return result


def verify_request(body, images, *, solver):
    hashes = []
    for message in body["messages"]:
        if isinstance(message["content"], list):
            for item in message["content"]:
                if item["type"] == "image_url":
                    source = item["image_url"]["url"]
                    if not source.startswith("data:image/png;base64,"):
                        raise ValueError("Untrusted image transport")
                    hashes.append(digest(b64decode(source.split(",", 1)[1], validate=True)))
    if (hashes != images or body["model"] != ds.MODEL or body.get("temperature") != 0
            or body.get("max_tokens") != (16384 if solver else 18096)
            or (solver and body.get("top_p") != 1)):
        raise ValueError("DV request mismatch")
    return dict(image_sha256=hashes, model=body["model"], max_tokens=body["max_tokens"],
                temperature=body["temperature"], top_p=body.get("top_p"),
                reasoning_effort=body.get("reasoning_effort"),
                request_sha256=digest(json.dumps(body, sort_keys=True).encode()))


async def solve(base, out, case, data, live):
    from harness.contracts import Limits
    from harness.runtime.models import ScriptedModelAdapter, result_step
    from . import product

    if os.getenv("DARA_EVAL_FORMAL_KEY_ENV") != ds.KEY:
        raise ValueError("Set the approved DeepSeek profile")
    image = b64decode(data["image"], validate=True)
    cfg = replace(product.formal_config(), max_output_tokens=16384, max_retries=0,
                  temperature=0, extra_body={"top_p": 1.0}, timeout_sec=240)
    adapter = product.create_adapter(cfg)
    expected = [digest(image)]
    if (data["image_sha256"] != expected[0]
            or digest((base / "bank/hf/DV-Evol/tasks" / case / "fig.png").read_bytes()) != expected[0]):
        raise ValueError("Public image mismatch")

    async def before(request):
        if str(request.url) != ds.BASE + "/chat/completions":
            raise ValueError("Unexpected solver endpoint")
        record = verify_request(json.loads(request.content), expected, solver=True)
        save(out / "solver-request.json", record)

    class Recorder(ScriptedModelAdapter):
        supports_images = True

        async def next_step(self, context, *, max_output_tokens=None):
            body = adapter.build_request(context, max_output_tokens=max_output_tokens)
            body.update(body.pop("extra_body", {}))
            save(out / "probe-request.json", verify_request(body, expected, solver=True))
            return await super().next_step(context, max_output_tokens=max_output_tokens)

    try:
        adapter._client._client.event_hooks["request"].append(before)
        model = product.RecordingModel(adapter if live else Recorder([result_step("offline")], max_output_tokens=16384), 1, ())
        model.workspace_actions = True
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"DARAOS_HARNESS_VISION_ENABLED": "1"}):
            result = await image_turn(Path(tmp).resolve(), model, data["message"], image,
                                      limits=Limits(max_model_calls=1, max_tool_calls=1, timeout_sec=260))
        result.update(case=case, calls=model.calls, prompt_sha256=digest(data["message"].encode()))
        save(out / ("submission.json" if live else "probe-product.json"), result)
        return result
    finally:
        await adapter._client.close()


def native_judge(base, work):
    with ZipFile(base / "bank/source.zip") as z:
        for file in ("evaluator.py", "run_eval.py", "config.py", "prompt.py"):
            member = "evaluation_suite/dv_evolution/" + file
            path = work / member
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(components._archive_member(z, member))
    sys.path.insert(0, str(work))
    from evaluation_suite.dv_evolution import config, evaluator, run_eval
    if not all(Path(m.__file__).resolve().is_relative_to(work) for m in (config, evaluator, run_eval)):
        raise ValueError("Wrong upstream judge package")
    return config, evaluator, run_eval


def judge(base, out, work, modules, case, live, *, disable_thinking=False):
    config, evaluator, run_eval = modules
    target = work / "candidate" / case
    target.mkdir(parents=True)
    gold = work / "gold" / case
    gold.mkdir(parents=True)
    for ext in ("png", "csv"):
        path = base / "bank/hf/DV-Evol/gold" / case / ("gold." + ext)
        shutil.copyfile(path, gold / path.name)
        answer = out / ("result." + ext)
        if live and answer.is_file():
            shutil.copyfile(answer, target / answer.name)
    if not live:
        shutil.copyfile(base / "bank/hf/DV-Evol/tasks" / case / "fig.png", target / "result.png")
        probe = check_judge(run_eval, evaluator, work, "gemini-2.5-flash", case)
        save(out / "probe-judge.json", probe)
        return

    cfg = dict(config.model_config["gemini-2.5-flash"], api_key=os.environ[ds.KEY], api_version=None,
               model_name=ds.MODEL, base_url=ds.BASE, max_retries=1)
    if disable_thinking:
        cfg["generate_kwargs"] = dict(cfg["generate_kwargs"], extra_body={"thinking": {"type": "disabled"}})
    config.model_config[ds.MODEL] = cfg

    def before(request):
        if str(request.url) != ds.BASE + "/chat/completions":
            raise ValueError("Unexpected judge endpoint")
        inputs = [digest((gold / "gold.png").read_bytes()), digest((target / "result.png").read_bytes())]
        body = json.loads(request.content)
        record = verify_request(body, inputs, solver=False)
        if disable_thinking:
            if body.get("thinking") != {"type": "disabled"}:
                raise ValueError("DV judge thinking profile mismatch")
            record["thinking"] = "disabled"
        save(out / "judge-request.json", record)

    def after(response):
        if response.status_code == 200:
            row = json.loads(response.read())
            save(out / "judge-usage.json", dict(model=row.get("model"), usage=row.get("usage"),
                                               finish_reason=row["choices"][0].get("finish_reason")))

    with evaluator._make_client(cfg).with_options(max_retries=0, timeout=240) as client:
        client._client.event_hooks["request"].append(before)
        client._client.event_hooks["response"].append(after)
        with patch.object(evaluator, "_make_client", return_value=client):
            result = run_eval._eval_one((target, work / "gold", ds.MODEL, 0.5))
    usage = out / "judge-usage.json"
    reason = json.loads(usage.read_bytes()).get("finish_reason") if usage.exists() else None
    issue = grade_issue(result, finish_reason=reason)
    if issue:
        # Preserve the native fallback value for diagnosis only. Never expose
        # an empty response as a scored grade, and never request a new vote.
        save(out / "grade-raw.json", result)
        save(out / "grade-invalid.json", {"case": case, "status": "unscored", "score": None,
                                           "issue": issue, "finish_reason": reason})
        raise ValueError(f"Invalid visual judgment for {case}: {issue}")
    save(out / "grade.json", result)
    return result


def run(base, out, action):
    rows = pinned(base)
    ids = [item["instance_id"] for item in rows]
    out.mkdir(parents=True, exist_ok=True)
    if action == "check":
        save(out / "manifest.json", dict(sha256=INDEX, archive=DV_ARCHIVE_SHA256, assets=ASSETS, ids=ids,
             first_three=TASKS, absent=[k for k in ("dv-evol-074", "dv-evol-078") if k not in ids],
             hf_revision="9bbaca6a345f3328a6272fba3938e99fe3f359a0", release=ds.RELEASE))
    with TemporaryDirectory(dir=out) as tmp:
        work = Path(tmp)
        modules = native_judge(base, work) if action in ("check", "judge") else None
        for row in rows[:3]:
            case = row["instance_id"]
            folder = out / case
            folder.mkdir(exist_ok=True)
            visible = folder / "public.json"
            if action == "check":
                data = native(base, row, scratch=folder)
                if row["instruction"] not in data["message"]:
                    raise ValueError("Missing official instruction")
                save(visible, data)
                probe = asyncio.run(solve(base, folder, case, data, False))
                if not probe["verified"] or not (folder / "probe-request.json").exists():
                    raise ValueError("Product vision preflight failed")
                judge(base, folder, work, modules, case, False)
                save(folder / "checked.json", {"sha256": digest(visible.read_bytes())})
                print(case, "preflight passed", flush=True)
                continue
            if json.loads((folder / "checked.json").read_bytes())["sha256"] != digest(visible.read_bytes()):
                raise ValueError("Changed public input")
            data = json.loads(visible.read_bytes())
            if action == "solve":
                if (folder / "solver-request.json").exists():
                    print(case, "already requested", flush=True)
                    continue
                submission = asyncio.run(solve(base, folder, case, data, True))
                print(case, submission["verified"], len(submission["answer"]), flush=True)
                if not submission["verified"]:
                    break
                continue
            submission = json.loads((folder / "submission.json").read_bytes())
            if (not submission["verified"] or submission["case"] != case or
                    submission["prompt_sha256"] != digest(data["message"].encode())):
                raise ValueError("Invalid solver binding")
            if action == "render":
                if (folder / "render.json").exists():
                    continue
                report = native(base, row, submission["answer"], scratch=folder)
                if report["observations"] != data["observations"]:
                    raise ValueError("Rendered workspace did not reproduce the observed figure")
                files = report.pop("files")
                report["outputs"] = {}
                for name, raw in files.items():
                    body = b64decode(raw, validate=True)
                    report["outputs"][name] = digest(body)
                    (folder / name).write_bytes(body)
                report["submission_sha256"] = digest((folder / "submission.json").read_bytes())
                save(folder / "render.json", report)
                print(case, report["parsed"], sorted(files), flush=True)
            else:
                if (folder / "judge-request.json").exists() or (folder / "grade.json").exists():
                    print(case, "already graded or attempted", flush=True)
                    continue
                report = json.loads((folder / "render.json").read_bytes())
                if report["submission_sha256"] != digest((folder / "submission.json").read_bytes()):
                    raise ValueError("Changed submission")
                for name in ("result.csv", "result.png"):
                    file = folder / name
                    if file.is_symlink() or report["outputs"].get(name) != (digest(file.read_bytes())
                                                                          if file.is_file() else None):
                        raise ValueError("Changed rendered output")
                grade = judge(base, folder, work, modules, case, True)
                print(case, grade["score"], sorted(grade["dims"]), grade.get("error"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "solve", "render", "judge"))
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    run(args.base.resolve(), args.out.resolve(), args.action)
