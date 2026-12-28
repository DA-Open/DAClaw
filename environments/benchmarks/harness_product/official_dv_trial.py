"""A persistent DV-Evolution Python workspace with Dara Worker decisions and native scoring."""
import argparse
import asyncio
from base64 import b64decode
from dataclasses import replace
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from harness.contracts import ToolSpec
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import estimate_tokens
from . import interactive_worker as iw, official_dv_sample as dv, paper_deepseek as ds, product
from .official_data_sandbox import isolated_command
from .official_dv_observation import TRUNCATED

TOOLS = {"bash", "python", "local_db_sql", "finish", "load_image"}
CANARIES = ("gold.csv", "gold.png", "VLM_VIS_PROMPT_ZH", "Dimension_1", "judge-request.json", "DEEPSEEK_KEY")
SHELL = dv.SHELL.replace(f"{dv.PYTHON} /source/bridge.py",
    f"exec env -i PATH=$PATH OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 LANG=C.UTF-8 MPLBACKEND=Agg HOME=/tmp "
    # Native bash -lc resets PATH. Both Python entry points need the same plotting stack.
    f"PYTHONPATH=/tmp/agent:/deps:$({dv.PYTHON} -c 'import sysconfig;print(sysconfig.get_path(\"purelib\"))') "
    f"PYTHONDONTWRITEBYTECODE=1 {dv.PYTHON} -u /source/bridge.py")


def sources():
    return {name:dv.digest(Path(__file__).with_name(name+".py").read_bytes()) for name in (
        "official_dv_trial", "official_dv_sample", "official_dv_observation", "official_dv_bridge",
        "official_dv_visual", "official_data_sandbox", "interactive_worker", "product")}


def catalog(packet, row):
    if (packet["kind"] != "start" or set(packet["public"]) != set(dv.FILES)
            or row["instruction"] not in packet["prompt"]
            or any(x in json.dumps(packet) for x in CANARIES)):
        raise ValueError("Invalid public workspace or task")
    specs = []
    for entry in packet["tools"]:
        t = entry["function"]
        read = t["name"] in ("load_image", "local_db_sql")
        specs.append(ToolSpec(name=t["name"], description=t["description"], input_schema=t["parameters"],
                              read_only=read, side_effects=not read))
    if {s.name for s in specs} != TOOLS or len(specs) != len(TOOLS):
        raise ValueError("Invalid Python action catalog")
    return specs


async def packet(proc):
    while line := await proc.stdout.readline():
        if line.startswith(b"DV_NATIVE:"):
            return json.loads(line[len(b"DV_NATIVE:"):])
    raise RuntimeError("Missing DV environment response")


def observation(reply, previous, action, reference_sha):
    kind = reply["kind"]
    steps = reply["steps"]
    if steps > 60 or steps < previous or (steps == previous and kind != "invalid"):
        raise ValueError("Excessive or missing native step")
    if previous == 0 and kind != "invalid" and (kind != "image" or reply.get("path") != "fig.png"):
        raise ValueError("First action must load the reference")
    text = f"Observation (step {steps}/60): "
    if reply.get("repeated"):
        text += "You have repeated the same action. Switch to a different query or call finish. "
    if kind in ("image", "image_incomplete"):
        rows = reply["observations"]
        if (action["name"] != "load_image" or not rows or len(rows) != steps-previous
                or rows[0]["tool"] != "load_image" or any(r["length"] > 60000 for r in rows)
                or any(r["tool"] != "python" for r in rows[1:])):
            raise ValueError("Invalid observed page accounting")
        if kind == "image_incomplete":
            pages = reply["remaining_pages"]
            if ("image" in reply or not reply["truncated_by_generic_step"] or
                    (pages is None and steps < 59) or (pages is not None and
                     (type(pages) is not int or pages < 1 or pages < 60-steps))):
                raise ValueError("Invalid incomplete image receipt")
            text += (f"Preview incomplete after {len(rows)} native steps. No image attached. "
                     "Repeating this preview would leave no room for finish. "
                     "Use existing checks and call finish if the outputs are ready.")
            return dict(role="user", content=text)
        raw = b64decode(reply["image"], validate=True)
        digest = dv.digest(raw)
        if not raw.startswith(b"\x89PNG\r\n\x1a\n") or (reply["path"] == "fig.png" and digest != reference_sha):
            raise ValueError("Unbound native image")
        text += f"Loaded {reply['path']} via load_image plus {len(rows)-1} Python page reads. Image attached."
        return dict(role="user", content=text, images=[dict(media="image/png", data=reply["image"])])
    if (steps > previous+1 or kind not in ("observation", "finish", "invalid")
            or (kind != "invalid" and (action["name"] == "finish") != (kind == "finish"))
            or len(reply["observation"].removesuffix(TRUNCATED)) > 60000):
        raise ValueError("Invalid action or observation")
    return dict(role="user", content=text + reply["observation"])


def compact_observations(messages, specs, output_limit):
    """Compress only stale text in the model view. Keep original action receipts in run.history."""
    text = [{k: v for k, v in m.items() if k != "images"} for m in messages]
    # Leave room for the existing retry inside one Worker turn. Never size
    # image transport bytes as text or discard a reference or rendered figure.
    if 2 * (estimate_tokens(text, specs) + output_limit) <= iw.LIMITS.max_total_tokens:
        return 0
    omitted = 0
    for i in range(2, len(messages) - 4):
        msg = messages[i]
        content = msg.get("content", "")
        if (msg.get("role") != "user" or msg.get("images") or not content.startswith("Observation (step ")
                or len(content) <= 4096):
            continue
        marker = f"\n[Dara compressed {len(content)-2048} older characters. Recheck a narrow range if needed.]\n"
        messages[i] = msg | {"content": content[:1024] + marker + content[-1024:]}
        omitted += len(content) - 2048
    return omitted


def delivery_note(steps, image_cost, requests=0):
    left = 60 - steps
    calls = 60 - requests
    # The upstream agent enters its final phase before step 50. Image pages
    # consume native steps, while invalid decisions can exhaust requests first.
    if min(left, calls) <= 0 or min(left, calls) > max(11, image_cost + 2):
        return None
    note = (f"Dara budget: {left} native step{'s' if left != 1 else ''} left, "
            f"{calls} model request{'s' if calls != 1 else ''} left. "
            "Reserve one of each for finish. Stop exploring. ")
    if min(left, calls) > 1:
        note += (f"The last image used {image_cost} steps including page reads. New image sizes can differ. "
                 "If needed, save and check both outputs in one Python action. "
                 "Once ready, call finish without another preview.")
    else:
        note += "Call finish now if the outputs are ready."
    return {"role": "user", "kind": "budget_reminder", "content": note}


def unit_review(instruction, action, reply, requests):
    """Flag a potential denominator change in an explicit single-series export, never execute draft code."""
    code = action.get("args", {}).get("code")
    if (action.get("name") != "python" or not isinstance(code, str) or reply["kind"] != "observation"
            or max(reply["steps"], requests) > 58 or ".to_csv(" not in code
            or re.search(r"(?m)^\w*Error:|^Traceback ", reply["observation"])):
        return None

    def rates(text):
        return set(re.findall(r"\bper[ -]([a-z]{3,})\b", text.lower()))

    # Only compare an explicitly requested rate with a label used by the plot.
    axes = re.findall(r"""(?m)^[ \t]*\w+\.(?:set_)?[xy]label\(\s*["']([^'"\n]+)""", code)
    displayed = rates(" ".join(axes))
    if not displayed:
        titles = re.findall(r"""(?m)^[ \t]*\w+\.(?:set_)?title\(\s*["']([^'"\n]+)""", code)
        displayed = rates(" ".join(titles))
    expected = rates(instruction) & displayed
    if len(expected) != 1:
        return None
    denominator, = expected
    fields = re.findall(r"""(?m)^[ \t]*(\w+)\s*=\s*["']([^'"\n]*\([^'"\n()]+\))["']""", code)
    references = set(re.findall(r"(?:==|\[)\s*(\w+)\b", code))
    selected = [name for var, name in fields if var in references]
    # A direct label comparison may identify a measure, but also a place or a group.
    expr = re.sub(r"#[^\n]*", "", code)
    inline = re.findall(r"""\[\s*["']([^'"\n]+)["']\s*\]\s*==\s*["']([^'"\n]*\([^'"\n()]+\))["']""", expr)
    selected.extend(label for key, label in inline
                    if re.search(r"\b(?:indicator|measure|metric|series|variable)\b", key.replace("_", " "), re.I))
    if len(selected) != 1 or rates(selected[0]) or "/" in selected[0]:
        return None
    if re.search(r"(?i)(?:/|\.div(?:ide)?\()[^\n#]*(?:population|headcount|denominator|" + denominator + ")", code):
        return None
    return (f" Check the units. The field label omits the displayed denominator (per {denominator}). "
            "Verify the source or conversion. Preserve the requested metric and disclose any data issues.")


def directory_ack(action, reply):
    """The upstream Bash controller suppresses stdout for successful compound cd commands."""
    code = action.get("args", {}).get("code")
    return (action["name"] == "bash" and isinstance(code, str) and code.lstrip().startswith("cd ")
            and "&&" in code and reply.get("observation", "").startswith("The command to change directory to "))


def archive_outputs(run, out, files, reason):
    """Keep the produced bytes even if the native runner exits without an explicit finish."""
    run.update(stop_reason=reason, explicit_finish=reason == "finish",
               native_finished=reason in ("finish", "empty_tool_calls"))
    for name, body in files.items():
        raw = b64decode(body, validate=True)
        if (name not in {"result.csv", "result.png"} or not raw
                or (name == "result.png" and not raw.startswith(b"\x89PNG\r\n\x1a\n"))):
            raise ValueError("Invalid output")
        with (out/name).open("xb") as f:
            f.write(raw)
        run["outputs"][name] = dv.digest(raw)


def native_submission(run):
    """Keep native file collection separate from the agent's explicit submission rate."""
    if set(run["outputs"]) != {"result.csv", "result.png"} or not run["history"]:
        return False
    last = run["history"][-1]
    if not 0 < run["steps"] == last["reply"]["steps"] <= 60:
        return False
    if run["status"] == "delivered":
        return (run["explicit_finish"] and run["stop_reason"] == "finish"
                and last["action"]["name"] == last["reply"]["kind"] == "finish")
    if run["status"] != "artifacts_only" or run["explicit_finish"] or last["reply"]["kind"] == "finish":
        return False
    reason = run["stop_reason"]
    if reason == "step_limit":
        return run["steps"] == 60 and not last["reply"].get("stop")
    return reason in ("database_not_found", "repeated_action", "empty_tool_calls") and last["reply"].get("stop") == reason


def preview_review(reply, reference_sha):
    """Review the first actual candidate preview while there is time to edit and finish."""
    if (reply["kind"] != "image" or reply["path"] != "result.png"
            or reply["image_sha256"] == reference_sha or reply["steps"] > 58):
        return ""
    return ("\nDara chart review: compare this render to the requested changes and reference. "
            "Remove unnecessary decorations or annotations introduced by the draft. "
            "Check the saved table includes the actual plotted fields. Preserve supplied field "
            "names, and label derived fields consistently with the source's terminology, case and units.")


async def interact(proc, row, out, run, adapter, live):
    welcome = await packet(proc)
    specs = catalog(welcome, row)
    dv.save(out / "public.json", welcome)
    run["public_sha256"] = dv.digest((out / "public.json").read_bytes())
    requests = run["requests"]
    images = []
    messages = [dict(role="system",content=(
        'The task requires the first tool call to be load_image with {"file_path":"fig.png"}. '
        "Inspect other files only after loading the reference. "
        "Use exactly one of the native tools per turn. Pass arguments directly to the named tool, "
        "never wrapped in an args field. Use the python tool with its required code field for plotting. "
        "The sandbox persists across calls. "
        "The image transport uses extra Python actions if the original observation is truncated; "
        "they count towards the 60-step limit. Prefer small, focused observations. "
        "Check the data grain before plotting. If several rows match one requested observation, "
        "distinguish exact repeats from conflicting values. Resolve conflicts from the supplied evidence, "
        "never from row order alone, and disclose material assumptions in finish. "
        "Save both outputs early. Before finish, reopen the saved table and chart with the native tools. "
        "Check the chart is readable and the saved table represents the plotted data with the right "
        "categories, values and units for the user's request.")),
        dict(role="user", content=welcome["prompt"])]
    script = [tool_step(("load_image", {"file_path":"fig.png"})),
              tool_step(("python", {})),
              result_step("A plan without a tool call"),
              tool_step(("python", {"code":"import csv\nwith open('data_new.csv') as f: print(next(csv.reader(f)))"})),
              tool_step(("python", {"code":"from pathlib import Path\nprint(Path('temp.py').exists())\n"
                                            "import matplotlib.pyplot as plt\nplt.savefig('probe.png')"})),
              tool_step(("bash", {"code":"python3 -c 'import numpy,pandas,matplotlib;print(1000+1001)'"})),
              tool_step(("load_image", {"file_path":"/workspace/probe.png"})),
              tool_step(("finish", {"content":"Offline transport check."}))]
    model = product.RecordingModel(adapter if live else ScriptedModelAdapter(script, max_output_tokens=16384),
                                   60, CANARIES)
    run["calls"] = model.calls
    def guard(role):
        if role != "agent" or len(model.calls) >= 60:
            raise ValueError("Exceeded DV model budget")

    def check(body):
        rec = dv.verify_request(body, images, solver=True)
        if (body.get("tools") != welcome["tools"] or any(x in json.dumps(body) for x in CANARIES)):
            raise ValueError("Unexpected tool catalog or hidden material")
        requests.append(rec)

    async def before(request):
        if str(request.url) != ds.BASE+"/chat/completions":
            raise ValueError("Solver endpoint mismatch")
        check(json.loads(request.content))

    async def decide(view, *, worker_context, max_output_tokens):
        turns = view["messages"]
        # The Worker sizes the textual transcript, while the provider accounts
        # visual tokens. Never charge the base64 transport as prompt text.
        text = [{k:v for k,v in m.items() if k!="images"} for m in turns]
        ctx = iw.native_context(worker_context,text,specs,"Complete the public visualization task.")
        ctx = ctx.model_copy(update={"messages": [*ctx.messages[:-len(text)],*turns]})
        if not live:
            body = adapter.build_request(ctx,max_output_tokens=max_output_tokens)
            body.update(body.pop("extra_body",{}))
            check(body)
        step = await model.next_step(ctx,max_output_tokens=max_output_tokens)
        if not step.tool_calls or any(c.get("invalid") for c in (step.message or {}).get("tool_calls", [])):
            return {}, step
        return [{"name":call.tool, "args":call.args} for call in step.tool_calls], step

    adapter._client._client.event_hooks["request"].append(before)
    with patch.object(iw.NativeWorkerModel, "max_output_tokens", 16384):
        async with iw.native_worker(ds.MODEL, guard, run["workers"], run["routes"]) as deliver:
            pending = []
            image_cost = 1
            directory_only = 0
            while run["steps"] < 60:
                if not pending:
                    omitted = compact_observations(messages, specs, model.max_output_tokens)
                    if omitted:
                        run.setdefault("history_compressions", []).append(
                            {"step": run["steps"], "omitted_characters": omitted})
                    note = delivery_note(run["steps"], image_cost, len(model.calls))
                    if note:
                        messages.append(note)
                    pending = await deliver("agent", {"messages":messages}, decide)
                if not pending:
                    # Send a missing call through the same native clock as all
                    # other invalid actions. Never increment just the host side.
                    pending = [{"name":None, "args":{}}]
                act = pending.pop(0)
                if act["name"] is not None and act["name"] not in TOOLS:
                    raise ValueError("Tool outside the native catalog")
                last_request = len(model.calls) >= 60 and not pending
                proc.stdin.write(json.dumps({**act, "more": bool(pending), "last_request": last_request}).encode()+b"\n")
                await proc.stdin.drain()
                result = await packet(proc)
                output = result.pop("files", {})
                if result.get("stop"):
                    run["steps"] = result["steps"]
                    run["history"].append(dict(action=act, reply=result))
                    archive_outputs(run, out, output, result["stop"])
                    return
                if run["steps"] == 0 and (result.get("kind") != "image" or result.get("path") != "fig.png"):
                    run["invalid_first_action"] = dict(name=act["name"],kind=result["kind"],steps=result["steps"])
                event = observation(result, run["steps"], act, run["reference_sha256"])
                if "unit_review_step" not in run and not pending:
                    if hint := unit_review(row["instruction"], act, result, len(model.calls)):
                        event["content"] += hint
                        run["unit_review_step"] = result["steps"]
                if directory_ack(act, result):
                    directory_only += 1
                    if directory_only == 3:
                        event["content"] += (" Several compound cd commands returned only directory confirmations. "
                                             "Use Python to compute and print a compact result directly, or run "
                                             "Bash from the current directory without a leading cd.")
                        run["directory_advice_step"] = result["steps"]
                if result["kind"] == "image":
                    image_cost = result["steps"] - run["steps"]
                    images.append(dv.digest(b64decode(result.pop("image"),validate=True)))
                    result["image_sha256"] = images[-1]
                    if "preview_review_step" not in run and (note := preview_review(result, run["reference_sha256"])):
                        event["content"] += note
                        run["preview_review_step"] = result["steps"]
                run["steps"] = result["steps"]
                run["history"].append(dict(action=act,reply=result))
                if act["name"] is not None:
                    messages.append(dict(role="assistant", content=act["name"]+"("+json.dumps(
                        act["args"],ensure_ascii=False)+")"))
                messages.append(event)
                print(row["instance_id"],run["steps"],act["name"],flush=True)
                if result["kind"] == "finish" or run["steps"] == 60 or last_request:
                    if not live:
                        if (run["history"][1]["reply"]["kind"] != "invalid"
                                or run["history"][2]["reply"]["kind"] != "invalid"
                                or run["history"][2]["action"]["name"] is not None
                                or run["history"][-2]["reply"]["kind"] != "image"
                                or "2001" not in run["history"][-3]["reply"]["observation"] or not any(
                                "True" in s["reply"].get("observation","") for s in run["history"])):
                            raise ValueError("No persistent file in the probe")
                    reason = ("finish" if result["kind"] == "finish" else
                              "step_limit" if run["steps"] == 60 else "model_call_limit")
                    archive_outputs(run, out, output, reason)
                    return
    raise RuntimeError("No native finish within 60 steps")


async def launch(base,row,out,live):
    cfg = replace(product.formal_config(), max_output_tokens=16384, max_retries=0,
                  temperature=0, extra_body={"top_p":1.0}, timeout_sec=240)
    if cfg.model != ds.MODEL or cfg.api_key_env != ds.KEY or cfg.base_url != ds.BASE or cfg.reasoning_effort != "low":
        raise ValueError("DeepSeek profile required")
    case = row["instance_id"]
    source = base/"bank/hf/DV-Evol/tasks"/case
    run = dict(case=case, status="failed", model=cfg.model if live else "scripted", release=ds.RELEASE,
               reference_sha256=dv.digest((source/"fig.png").read_bytes()), source=sources(), steps=0,
               inputs={k:dv.digest((source/k).read_bytes()) for k in dv.FILES},
               workers=[],routes=[],requests=[],history=[],outputs={})
    adapter = product.create_adapter(cfg)
    try:
        with TemporaryDirectory(dir=out) as tmp:
            folder=Path(tmp)
            dv.stage_workspace(base,row,folder)
            shutil.copyfile(Path(__file__).with_name("official_dv_bridge.py"),folder/"bridge.py")
            docker,name,cmd = isolated_command(folder,base/"linux311",SHELL)
            with (out/"container.log").open("xb") as log:
                proc = await asyncio.create_subprocess_exec(*cmd,stdin=asyncio.subprocess.PIPE,
                         stdout=asyncio.subprocess.PIPE,stderr=log,limit=50*1024*1024)
                try:
                    await asyncio.wait_for(interact(proc,row,out,run,adapter,live),timeout=1200)
                    proc.stdin.close()
                    if await asyncio.wait_for(proc.wait(),30):
                        raise RuntimeError("Environment exited abnormally")
                finally:
                    if proc.returncode is None:
                        proc.stdin.close()
                        await asyncio.to_thread(subprocess.run,docker+["rm","-f",name],capture_output=True,timeout=20)
                        await proc.wait()
        if not live:
            if not run["explicit_finish"]:
                raise ValueError("Incomplete scripted trial")
            run["status"] = "checked"
        elif set(run["outputs"]) != {"result.csv", "result.png"}:
            run["status"] = "incomplete"
        else:
            run["status"] = "delivered" if run["explicit_finish"] else "artifacts_only"
    finally:
        dv.save(out/"run.json",run)
        await adapter._client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase",choices=["check","solve","grade"])
    parser.add_argument("--base",required=True,type=Path)
    parser.add_argument("--out",required=True,type=Path)
    parser.add_argument("--case",required=True,choices=dv.TASKS)
    parser.add_argument("--check",type=Path)
    parser.add_argument("--deepseek",action="store_true")
    args=parser.parse_args()
    if (args.phase!="check") != args.deepseek or (args.phase=="solve") != bool(args.check):
        parser.error("solve needs --check; online phases need --deepseek")
    base,out=args.base.resolve(),args.out.resolve()
    row,=[r for r in dv.pinned(base) if r["instance_id"]==args.case]
    if args.phase=="solve":
        proof=json.loads((args.check/"run.json").read_bytes())
        if (proof["case"]!=args.case or proof["status"]!="checked" or proof["source"]!=sources()
                or not (args.check/"probe-judge.json").is_file()):
            raise ValueError("Missing current offline proof")
    if args.phase!="grade":
        out.mkdir(parents=True,exist_ok=False)
        asyncio.run(launch(base,row,out,args.deepseek))
    if args.phase=="solve":
        return
    if args.phase=="grade":
        run=json.loads((out/"run.json").read_bytes())
        if (not native_submission(run) or run["model"]!=ds.MODEL or run["case"]!=args.case
                or run["source"]!=sources() or not all(w["verified"] for w in run["workers"])
                or not all(run["outputs"][f]==dv.digest((out/f).read_bytes()) for f in ("result.png","result.csv"))):
            raise ValueError("Unbound native submission")
        dv.save(out/"grade-lock.json",dict(run_sha256=dv.digest((out/"run.json").read_bytes())))
    with TemporaryDirectory(dir=out) as tmp:
        work=Path(tmp)
        result=dv.judge(base,out,work,dv.native_judge(base,work),args.case,args.deepseek,disable_thinking=True)
        if result:
            print(args.case,result["score"],flush=True)


if __name__=="__main__":
    main()
