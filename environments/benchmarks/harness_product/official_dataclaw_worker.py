"""Let Dara authorize each native OpenClaw action. No task material beyond the public transcript."""
import argparse
import asyncio
from base64 import b64decode, b64encode
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory
from time import time

from harness.contracts import Limits, ToolSpec
from harness.runtime.messages import Message
from harness.runtime.models.scripted import result_step, tool_step

from . import paper_deepseek as ds, product
from .interactive_worker import NativeWorkerModel, native_context
from .official_dataclaw_native import CASES, TAG, RELEASE_SHA256, components, prepare, select
from .personal_common import new_conversation, product_turn
from .session import product_session

CAP, OUTPUT = 40, 16384
LIMITS = Limits(max_model_calls=1, max_tool_calls=1, max_total_tokens=128000, timeout_sec=180)
IMAGE = "sha256:73f18a8e89381810a0e23d13eb646d778a76624172b93eac6e8113cc5c675e10"
PROFILE = "openclaw-native-worker"
TOOLS = ("read", "edit", "write", "exec", "process", "cron", "sessions_list", "sessions_history",
         "sessions_send", "sessions_yield", "sessions_spawn", "subagents", "session_status",
         "web_search", "web_fetch", "memory_search", "memory_get")
PRIVATE = ("qa_gold/", "## Expected Behavior", "llm_judge_rubric", "grading_criteria",
           *(key.partition("_industry")[0] for key in CASES),
           "DEEPSEEK_KEY", "dara-continuous-1224", "Return only a Python program in a code block.")
CHECK = "offline-workspace-ok"


def digest(body):
    return sha256(body).hexdigest()


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def stage(bank, prior, out, live, *, sample=None):
    if (prior is None) == (sample is None) or (sample is not None and sample not in CASES):
        raise ValueError("Choose one known sample or one recovery batch")
    release = json.loads((out.parent / "loaded-release.json").read_bytes())
    if release["image"] != IMAGE or release["tag"] != TAG or release["sha256"] != RELEASE_SHA256:
        raise ValueError("Release not verified")
    if prior is not None:
        previous = json.loads((prior / "visible.json").read_bytes())
        cases, audit = select(prior, previous)
        selection = {"prior": audit}
    else:
        cases = (sample,)
        selection = {"sample": sample}
    key, = cases
    out.mkdir(exist_ok=False)
    prompts, sources = prepare(bank, out / "public-workspace", cases=cases)
    if len(sources) != 19 or (prior is not None and prompts != {key: previous[key]}):
        raise ValueError("Unexpected public files")
    # These legacy prompts are used only to bind the selection to the old receipts.
    with components._checked_archive(bank, "dataclawbench") as z:
        task = components._archive_member(z, "tasks/" + key + ".md").decode("utf-8-sig")
    prompt = task.split("## Prompt", 1)[1].split("## Expected Behavior", 1)[0].strip()
    if not prompt or len(prompt) > 7500 or any(s in prompt for s in PRIVATE):
        raise ValueError("Unexpected public task")
    (out / "prompt.txt").write_text(prompt, encoding="utf-8", newline="\n")
    info = dict(tag=TAG, image=IMAGE, release_sha256=RELEASE_SHA256, expected=cases, **selection,
                workspace_sha256=sources, workspace=dict(files=sources), prompt_sha256=digest(prompt.encode()),
                live=live, protocol=PROFILE, max_solver_requests=CAP, max_output_tokens=OUTPUT,
                timeout_seconds=1200, turns=[], items={}, judged=False)
    save(out / "report.json", info)
    return prompt, info


def user_text(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or len(content) != 1 or content[0].get("type") != "text":
        raise ValueError("Unexpected native message format")
    return content[0]["text"]


def _native_request_matches(text, prompt):
    """Accept the task verbatim, with only OpenClaw's optional UTC timestamp."""
    if not isinstance(text, str) or not prompt or not text.endswith(prompt):
        return False
    prefix = text[:-len(prompt)]
    return not prefix or re.fullmatch(
        r"\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) [0-9]{4}-[0-9]{2}-[0-9]{2} (?:[01][0-9]|2[0-3]):[0-5][0-9] UTC\] ",
        prefix,
    ) is not None


def native_view(data, prompt, echoes):
    raw = json.loads(data)
    roles = [m["role"] for m in raw["messages"]]
    if (raw["model"] != ds.MODEL or raw.get("n", 1) != 1 or raw["stream"] is not True
            or raw.get("max_completion_tokens") != OUTPUT or roles[:2] != ["system", "user"]
            or roles.count("user") != 1 or not _native_request_matches(user_text(raw["messages"][1]["content"]), prompt)
            or (len(roles) > 2 and roles[-1] != "tool")):
        raise ValueError("OpenClaw task or role changed")
    tools = [t["function"] for t in raw["tools"]]
    if tuple(f["name"] for f in tools) != TOOLS:
        raise ValueError("Unexpected official tool catalog")
    specs = [ToolSpec(name=f["name"], description=f.get("description") or "",
                      input_schema=f["parameters"], read_only=False, side_effects=True) for f in tools]
    messages, names, cursor = [], {}, 0
    for source in raw["messages"]:
        calls = [{"id": c["id"], "name": c["function"]["name"], "args": json.loads(c["function"]["arguments"])}
                 for c in source.get("tool_calls", [])]
        # The OpenClaw provider normalizes tool IDs. Bind the ordered actions and
        # arguments, then restore each provider's original ID in both messages.
        native = None
        if calls:
            if cursor >= len(echoes):
                raise ValueError("Unbound tool history")
            expected, native = echoes[cursor]
            cursor += 1
            for actual, recorded in zip(calls, expected, strict=True):
                if (actual["name"], actual["args"]) != (recorded["name"], recorded["args"]):
                    raise ValueError("Native action differs from Worker decision")
                names[actual["id"]] = recorded
            calls = expected
        prior = names[source["tool_call_id"]] if source["role"] == "tool" else {}
        messages.append(Message(role=source["role"], content=user_text(source.get("content") or ""),
                                tool_calls=calls, native=native, tool_call_id=prior.get("id"), name=prior.get("name")).to_dict())
    if cursor != len(echoes):
        raise ValueError("Native transcript omits actions")
    return messages, specs


def response(decision, row):
    payload = dict(role="assistant", content=decision["text"])
    if calls := decision.get("calls"):
        payload["tool_calls"] = [dict(id=c["id"], type="function", index=i,
                                      function=dict(name=c["name"], arguments=json.dumps(c["args"], ensure_ascii=False)))
                                 for i, c in enumerate(calls)]
    header = dict(id="chatcmpl-" + row["decision_sha256"], object="chat.completion.chunk",
                  created=int(time()), model=ds.MODEL)

    def chunk(delta, finish=None):
        item = dict(**header, choices=[dict(index=0, delta=delta, finish_reason=finish)])
        if finish:
            item["usage"] = row["usage"]
        return "data: " + json.dumps(item) + "\n\n"

    return (chunk(payload) + chunk({}, "tool_calls" if calls else "stop") + "data: [DONE]\n\n").encode()


def inconclusive_exec(message):
    """Detect a blank or banner-only command result without interpreting data values."""
    if message.get("role") != "tool" or message.get("name") != "exec":
        return False
    lines = [line.strip() for line in message.get("content", "").splitlines() if line.strip()]
    return all(re.fullmatch(r"(?:={2,}|-{3,}|#{2,})(?:\s+[^\d]{1,160})?", line) for line in lines)


def worker_policy(*, inconclusive=False):
    """General decision policy, with no change to tool responses or task evidence."""
    reminder = ""
    if inconclusive:
        reminder = (
            " The latest command appears to contain only headings or no output. It does not establish "
            "a numerical result, including zero. Check whether earlier evidence supports the answer. "
            "If needed and time permits, confirm that the selected data actually matched the request. "
            "Use the user's missing-data instructions when applicable."
        )
    return Message(role="system", content=(
        "Use the native OpenClaw tools and deliver the user's final answer directly in chat. "
        "Inspect small samples or schema summaries. Use installed tools and libraries. "
        "Before answering, check the units and calculation. For comparisons, keep each value tied to its "
        "entity and distinguish a directed change from an absolute gap. Follow the requested output format."
        f"{reminder}"
    )).to_dict()


async def turn(system, api, model, adapter, raw, prompt, echoes, row):
    messages, specs = native_view(raw, prompt, echoes)
    row["inconclusive_exec"] = inconclusive_exec(messages[-1])
    messages.insert(0, worker_policy(inconclusive=row["inconclusive_exec"]))
    user_bytes = messages[2]["content"].encode("utf-8")
    row.update(native_user_sha256=digest(user_bytes), native_user_bytes=len(user_bytes))
    marker = "Native turn " + digest(raw)
    row.update(input_sha256=digest(raw), roles=[m["role"] for m in messages], tools=[s.name for s in specs],
               verified=False, observed_public_count=messages[-1].get("content") == "19")

    async def decide(view, *, worker_context, max_output_tokens):
        context = native_context(worker_context, messages, specs, "Follow the native OpenClaw task.")
        if max_output_tokens != OUTPUT:
            raise RuntimeError("Worker changed the output window")
        step = await adapter.next_step(context, max_output_tokens=max_output_tokens)
        if step.model not in {ds.MODEL, ds.RELEASE, "scripted"}:
            raise RuntimeError("Unexpected served model")
        usage = step.usage
        row.update(model=step.model, usage=dict(prompt_tokens=usage.input_tokens, completion_tokens=usage.output_tokens,
                                               total_tokens=usage.input_tokens + usage.output_tokens))
        msg = step.message or {}
        finish = (msg.get("native") or {}).get("finish_reason")
        if step.tool_calls:
            if (finish not in {None, "tool_calls"} or any(c.get("invalid") for c in msg.get("tool_calls", ()))
                    or any(c.tool not in TOOLS or not c.native_call_id for c in step.tool_calls)):
                raise ValueError("Malformed OpenClaw tool call")
            calls = [dict(id=c.native_call_id, name=c.tool, args=c.args) for c in step.tool_calls]
            row["actions"] = [c["name"] for c in calls]
            echoes.append((calls, msg.get("native")))
            return dict(calls=calls, text=msg.get("content") or ""), step
        if step.candidate is None or finish not in {None, "stop"} or not step.candidate.summary.strip():
            raise ValueError("No final answer")
        row["actions"] = []
        return dict(text=step.candidate.summary), step

    model.pending = ("agent", {}, marker, decide)
    model.task_id, model.calls, model.errors = None, 0, []
    try:
        cid = await new_conversation(api, "Native simulation")
        result = await product_turn(system, api, cid, marker + "\n" + prompt, "native-turn")
        task, reply = result["task"], result["reply"]
        row.update(task_id=task["id"], status=task["status"], result_ref=task["result_ref"],
                   capability=task["effective_capability"], verification=task["verification"])
        if not result["verified"] or reply["status"] != "succeeded" or model.calls != 1:
            raise RuntimeError("Dara Worker did not verify the native decision")
        body = reply["text"]
        if reply.get("preview_truncated"):
            path = f"/conversations/{cid}/messages/{reply['id']}/artifacts/{task['result_ref']}/view"
            if reply.get("full_text_url") != path:
                raise ValueError("Native publication reference mismatch")
            body = (await api.get(path)).raise_for_status().content.decode("utf-8")
        decision = json.loads(body)["decision"]
        row.update(verified=True, decision_sha256=digest(body.encode()))
        return decision
    finally:
        row.update(attempts=model.calls, errors=model.errors)
        model.pending = None


def wsl(path):
    path = path.resolve(strict=True).as_posix()
    if path[1:3] != ":/":
        raise ValueError("Expected local drive path")
    return "/mnt/" + path[0].lower() + path[2:]


def command(bank, deps, out):
    interpreter = os.environ.get("DARA_DATACLAW_WSL_PYTHON", "/usr/bin/python3.13")
    if not PurePosixPath(interpreter).is_absolute() or "\x00" in interpreter:
        raise ValueError("DARA_DATACLAW_WSL_PYTHON must be an absolute path in the WSL distribution")
    root = Path(__file__).parents[3]
    return ["wsl.exe", "-d", "Ubuntu-22.04", "--exec", "env", "-i", "PATH=/usr/bin:/bin", "HOME=/tmp",
            "LANG=C.UTF-8", "PYTHONDONTWRITEBYTECODE=1", "PYTHONPATH=" + ":".join(map(wsl, [deps, root, root / "src"])),
            interpreter, "-B", "-m",
            __package__ + ".official_dataclaw_openclaw", wsl(bank), wsl(out)]


async def run(bank, prior, deps, out, live, checked=None, *, sample=None):
    prompt, report = stage(bank, prior, out, live, sample=sample)
    key, = report["expected"]
    if live:
        pre = json.loads((checked / "report.json").read_bytes())
        if (pre["live"] or not pre["check_passed"] or pre["protocol"] != PROFILE or pre["image"] != IMAGE
                or pre["max_solver_requests"] != CAP or pre["expected"] != [key] or pre.get("sample") != sample
                or pre["workspace_sha256"] != report["workspace_sha256"] or pre["prompt_sha256"] != report["prompt_sha256"]
                or os.getenv("DARA_EVAL_FORMAL_KEY_ENV") != ds.KEY or not os.getenv(ds.KEY)):
            raise ValueError("Missing native preflight or credential")
        config = product.formal_config()
        if config.provider != "deepseek" or config.model != ds.MODEL or config.max_retries:
            raise ValueError("Expected the single-attempt DeepSeek profile")
        inner = product.create_adapter(replace(config, max_output_tokens=OUTPUT))
    else:
        inner = product.ScriptedModelAdapter([tool_step(("exec", {"command": "find database -type f | wc -l"})),
                                              result_step(CHECK)], max_output_tokens=OUTPUT)
    adapter = product.RecordingModel(inner, CAP, PRIVATE)
    report["calls"] = adapter.calls
    model = NativeWorkerModel(inner.model, lambda role: None)
    model.max_output_tokens = OUTPUT
    echoes, rows = [], report["turns"]
    failed = decision = None
    closed = False
    try:
        with TemporaryDirectory(prefix="native-dara-") as runtime, product.track_attempts(out):
            async with product_session(Path(runtime).resolve(), model, limits=LIMITS) as (system, api, routes):
                with subprocess.Popen(command(bank, deps, out), stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
                    while line := await asyncio.to_thread(proc.stdout.readline):
                        if line.strip() == b"CLOSED":
                            closed = True
                            continue
                        if not line.startswith(b"TURN "):
                            continue
                        reply = b"DENY\n"
                        if not failed:
                            try:
                                if len(rows) >= CAP or (decision and not decision.get("calls")):
                                    raise ValueError("No further requests allowed")
                                if not rows and live:
                                    (out.parent / ("attempt-" + key)).touch(exist_ok=False)
                                rows.append({})
                                decision = await turn(system, api, model, adapter, b64decode(line[5:].strip(), validate=True),
                                                      prompt, echoes, rows[-1])
                                reply = b64encode(response(decision, rows[-1])) + b"\n"
                                print(len(rows), rows[-1]["model"], rows[-1]["actions"], rows[-1]["usage"], flush=True)
                            except Exception as exc:
                                failed = exc
                            finally:
                                save(out / "report.json", report)
                        proc.stdin.write(reply)
                        proc.stdin.flush()
                    code = proc.wait()
                report["routes"] = list(dict.fromkeys(routes))
                if failed:
                    raise failed
                if code or not closed or not decision or decision.get("calls"):
                    raise RuntimeError("Native agent did not finish")
                result = json.loads((out / key / "native.json").read_bytes())
                if (result["answer"].strip() != decision["text"].strip() or not result["complete_trace"]
                        or result["transcript_sha256"] != digest((out / key / "chat.jsonl").read_bytes())
                        or result["usage"]["request_count"] != len(rows) or len(adapter.calls) != len(rows)):
                    raise RuntimeError("Native delivery differs from the verified Worker reply")
                if not live:
                    if len(rows) != 2 or not rows[-1]["observed_public_count"] or result["answer"] != CHECK:
                        raise RuntimeError("Offline tool round trip failed")
                    report["check_passed"] = True
                report["items"][key] = result
    finally:
        save(out / "report.json", report)
        if live:
            await inner._client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "solve"))
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--prior", type=Path)
    choice.add_argument("--sample", choices=CASES)
    for name in ("bank", "deps", "out", "checked"):
        parser.add_argument("--" + name, type=Path, required=name != "checked")
    args = parser.parse_args()
    asyncio.run(run(args.bank.resolve(), args.prior, args.deps, args.out.resolve(), args.action == "solve",
                    args.checked, sample=args.sample))
