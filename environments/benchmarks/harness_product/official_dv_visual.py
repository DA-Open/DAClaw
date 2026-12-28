"""Test image delivery offline and run native DV-Evolution visual grading only on explicit request."""
import argparse
import asyncio
from base64 import b64decode
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from .official_dvworld import CASES, DV_ARCHIVE_SHA256, components, prepare


def digest(data):
    return sha256(data).hexdigest()


def grade_issue(result, *, finish_reason="stop"):
    """Validate completeness of a native visual response without rescoring it."""
    if result.get("error"):
        return "upstream_error"
    body = result.get("model_raw")
    if not isinstance(body, str) or not body.strip():
        return "missing_visual_response"
    if finish_reason != "stop":
        return "incomplete_visual_response"
    dims = result.get("dims")
    if not isinstance(dims, dict) or set(dims) != {"Dimension_1", "Dimension_2", "Dimension_3"}:
        return "incomplete_visual_dimensions"
    fields = [*dims.values(), result.get("s_vis"), result.get("s_table"), result.get("score")]
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in fields):
        return "invalid_visual_result"
    return None


def stage(bank, assets, run, temp):
    archive = bank / "source.zip"
    if digest(archive.read_bytes()) != DV_ARCHIVE_SHA256:
        raise ValueError("DV release mismatch")
    with ZipFile(archive) as z:
        for file in ("evaluator.py", "run_eval.py", "config.py", "prompt.py"):
            member = "evaluation_suite/dv_evolution/" + file
            path = temp / member
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(components._archive_member(z, member))
    original = json.loads((run / "report.json").read_bytes())
    if set(original["items"]) != set(CASES) or original["inputs"] != prepare(bank)[1]:
        raise ValueError("Unbound DV-Evolution inputs")
    for case in CASES:
        for name in ("gold.png", "gold.csv", "result.png", "result.csv"):
            if name.startswith("gold"):
                relative = Path("DV-Evol/gold") / case / name
                source = bank / "hf" / relative
                if not source.is_file():
                    source = assets / "assets" / relative
                    receipt = json.loads(Path(str(source) + ".receipt.json").read_bytes())
                    if digest(source.read_bytes()) != receipt["sha256"]:
                        raise ValueError("Changed external gold")
                dest = temp / "gold" / case / name
            else:
                source = run / case / name
                if name == "result.csv" and not source.exists():
                    continue
                dest = temp / "candidate" / case / name
            if not source.is_file() or source.is_symlink():
                raise ValueError(f"Missing or inadmissible {case}/{name}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)


async def image_turn(directory, model, message, image, *, limits=None):
    """Upload the actual public figure and check the content that reaches the model adapter."""
    from .personal_common import new_conversation
    from .session import product_session

    from .product import is_verified, published_reply_text, record_task

    async with product_session(directory, model, limits=limits) as (system, api, routes):
        if not system.dialogue.vision_enabled:
            raise ValueError("Dara image transport disabled")
        cid = await new_conversation(api, "Chart task")
        url = f"/conversations/{cid}"
        attachment = (await api.post(url + "/attachments", params={"filename": "fig.png"},
                                     headers={"Idempotency-Key": "source-figure"}, content=image))
        file = attachment.raise_for_status().json()
        receipt = (await api.post(url + "/messages", json=dict(mode="text", text=message, attachment_ids=[file["id"]]),
                                  headers={"Idempotency-Key": "chart-request"})).raise_for_status().json()
        report = await system.worker().run_once()
        if report is None or report.task_id != receipt["task_id"]:
            raise ValueError("Unexpected image task")
        task = await record_task(api, system, report)
        page = (await api.get(url + "/messages", params={"around": receipt["reply_id"]})).raise_for_status().json()
        reply, = (item for item in page["items"] if item["id"] == receipt["reply_id"])
        text = await published_reply_text(api, url + "/messages", reply, task["result_ref"])
        return {"answer": text or "", "verified": is_verified(task), "routes": routes,
                "status": reply["status"], "preview_truncated": bool(reply.get("preview_truncated")),
                "task": task}


async def verify_transport(bank):
    from harness.runtime.models import ScriptedModelAdapter, result_step

    class Recorder(ScriptedModelAdapter):
        supports_images = True

    output = {}
    messages, _ = prepare(bank)
    for key in CASES:
        model = Recorder([result_step("[offline image transport probe]")])
        body = (bank / "hf/DV-Evol/tasks" / key / "fig.png").read_bytes()
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"DARAOS_HARNESS_VISION_ENABLED": "1"}):
            await image_turn(Path(folder).resolve(), model, messages[key], body)
        hashes = [digest(b64decode(im["data"], validate=True)) for call in model.calls
                  for m in call.messages for im in m.get("images", [])]
        if hashes != [digest(body)]:
            raise ValueError("The solver did not receive exactly the original public figure")
        output[key] = hashes[0]
    return output


class _Intercepted(BaseException):
    pass


def check_judge(native, evaluator, folder, model, case):
    seen = []

    def intercept(**request):
        seen.extend(digest(b64decode(c["image_url"]["url"].split(",", 1)[1], validate=True))
                    for c in request["messages"][0]["content"] if c["type"] == "image_url")
        raise _Intercepted

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=intercept)))
    with patch.object(evaluator, "_make_client", return_value=fake):
        try:
            native._eval_one((folder / "candidate" / case, folder / "gold", model, 0.5))
        except _Intercepted:
            pass
    expected = [digest((folder / base / case / f"{name}.png").read_bytes())
                for base, name in (("gold", "gold"), ("candidate", "result"))]
    if seen != expected:
        raise ValueError("Wrong visual judge image pair")
    return {"gold": seen[0], "candidate": seen[1]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "judge"))
    for key in ("bank", "assets", "run", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--model", default="gemini-2.5-flash")
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(dir=out) as tmp:
        root = Path(tmp)
        stage(args.bank, args.assets, args.run, root)
        sys.path.insert(0, str(root))
        from evaluation_suite.dv_evolution import config, evaluator, run_eval
        if not Path(evaluator.__file__).resolve().is_relative_to(root):
            raise ValueError("Wrong DV package")
        if args.model not in config.VISION_CAPABLE_MODEL_CONFIGS:
            raise ValueError("No upstream visual judge profile")
        endpoint = os.getenv("DV_EVOL_BASE_URL", "")
        ready = bool(re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?(?:/[\w./-]*)?", endpoint)
                     and os.getenv("DV_EVOL_API_KEY"))
        report = dict(action=args.action, model=args.model, judge_endpoint_ready=ready,
                      current_profile_image_transport=os.getenv("DARAOS_HARNESS_VISION_ENABLED") == "1",
                      previous_solver_saw_images=json.loads((args.run / "report.json").read_bytes())["model_received_image"],
                      remote_solver_vision_verified=False, visual_scored=False,
                      probe_input_sha256=asyncio.run(verify_transport(args.bank)),
                      judge_image_sha256={key: check_judge(run_eval, evaluator, root, args.model, key) for key in CASES})
        (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        if args.action == "judge":
            if not ready:
                raise ValueError("DV_EVOL_API_KEY and DV_EVOL_BASE_URL are required")
            config.model_config[args.model].update(base_url=endpoint, max_retries=1)
            argv = ["run_eval.py", "--inputs", str(root / "candidate"), "--gold-dir", str(root / "gold"),
                    "--out-dir", str(out), "--workers", "1", "--model", args.model]
            with patch.object(sys, "argv", argv):
                run_eval.main()
            result = json.loads((out / "candidate" / f"dv-evol-results-{args.model}.json").read_bytes())
            if (sorted(r["case"] for r in result["results"]) != sorted(CASES)
                    or any(grade_issue(r) for r in result["results"])):
                raise ValueError("Incomplete visual grades")
            report.update(visual_scored=True, summary=result["summary"])
            (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(args.action, len(report["judge_image_sha256"]), "scored", report["visual_scored"])


if __name__ == "__main__":
    main()
