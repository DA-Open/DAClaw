"""Dara controls the notebook assistant and reflection. Code executes only inside Docker."""
import argparse
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from harness.runtime.models import ScriptedModelAdapter, result_step
from . import dsbench_autogen as ds, paper_deepseek as provider, product
from .interactive_worker import native_worker
from .official_data_sandbox import isolated_command
from .personal_live import dara_text

MAX_REQUESTS = 12  # Initial answer, at most ten auto replies, one reflection.
BLOCKED = ("compute_answer.py", "answers.json", "data_old.zip", "DSBENCH_RPC:", "DEEPSEEK_KEY", "grader_secret")
SUMMARY = "Summarize the takeaway from the conversation. Do not add any introductory phrases."
PREFIX = b"DSBENCH_RPC:"


def save(path, data):
    with path.open("x", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def validate(request, expected):
    if (request["kind"] not in ("summary", "assistant")
            or request["prompt_sha256"] != expected["prompt_sha256"]
            or request["workbook_sha256"] != expected["workbook_sha256"]):
        raise ValueError("Wrong notebook or workbook")
    view = [{"role": m["role"], "content": m["content"]} for m in request["messages"]]
    if (not view or any(m["role"] not in ("system", "user", "assistant")
                        or not isinstance(m["content"], str) for m in view)
            or not any(ds.digest(m["content"].encode()) == expected["prompt_sha256"] for m in view)
            or (view[-1]["content"] == SUMMARY) != (request["kind"] == "summary")
            or any(token in json.dumps(view) for token in BLOCKED)):
        raise ValueError("Unbound DSBench turn")
    return view


async def dialogue(proc, model, expected, run):
    delivered = None
    decide = dara_text(model)

    def guard(role):
        if role not in ("assistant", "summary") or len(model.calls) >= MAX_REQUESTS:
            raise ValueError("Exceeded notebook call budget")

    async with native_worker(provider.MODEL, guard, run["workers"], run["routes"]) as deliver:
        while True:
            line = await proc.stdout.readline()
            if not line:
                raise RuntimeError("No complete notebook result")
            if not line.startswith(PREFIX):
                continue
            packet = json.loads(line[len(PREFIX):])
            kind = packet["kind"]
            if kind == "end":
                if (not delivered or packet["summary_sha256"] != ds.digest(delivered.encode())
                        or packet["requests"] != len(run["workers"]) or not all(w["verified"] for w in run["workers"])):
                    raise ValueError("Summary is not a verified Worker result")
                run.update(native=packet)
                return delivered
            if delivered is not None:
                raise ValueError("New request after reflection")
            messages = validate(packet, expected)
            # This is a Dara formatting rule, not a change to the workbook,
            # notebook executor, observation stream or reflection prompt.
            if kind == "assistant":
                messages.insert(0, {"role": "system", "content": (
                    "The only execution interface here is AutoGen's Markdown code executor. "
                    "Use one complete fenced Python block to inspect or analyze the actual workbook. "
                    "Start with three backticks followed immediately by python and a newline, "
                    "then the code, newline, and three closing backticks on their own line. "
                    "A plain script, XML, JSON or a proposed tool call does not execute. "
                    "Only end with TERMINATE after observing the result; never append it to code.")})
            reply = await deliver(kind, {"messages": messages}, decide)
            if (not isinstance(reply, str) or not reply.strip()
                    or model.calls[-1].get("finish_reason") == "length"):
                raise ValueError("No complete agent response")
            if kind == "summary":
                delivered = reply
            run["workers"][-1].update(fenced_python=chr(96)*3+"python" in reply.lower(),
                                       terminated=reply.rstrip().endswith("TERMINATE"),
                                       response_sha256=ds.digest(reply.encode()))
            usage = run["workers"][-1]["usage"]
            counts = dict(prompt_tokens=usage["input_tokens"], completion_tokens=usage["output_tokens"],
                          total_tokens=usage["total_tokens"])
            proc.stdin.write(json.dumps(dict(text=reply, usage=counts)).encode() + b"\n")
            await proc.stdin.drain()


async def launch(args):
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    proof = json.loads(args.probe.read_bytes())
    live = args.deepseek
    if live:
        check = json.loads(args.check.read_bytes())
        if (check["mode"] != "offline" or check["status"] != "checked"
                or check["probe"] != ds.digest(args.probe.read_bytes())
                or check["source"] != sources()):
            raise ValueError("Missing matching offline validation")
    run = dict(mode="live" if live else "offline", case=args.question, source=sources(),
               model=provider.MODEL if live else "scripted", release=provider.RELEASE,
               probe=ds.digest(args.probe.read_bytes()), status="failed", routes=[], workers=[])
    cfg = replace(product.formal_config(), temperature=0, max_retries=0)
    if cfg.model != provider.MODEL or cfg.api_key_env != provider.KEY or cfg.base_url != provider.BASE:
        raise ValueError("Requires the explicit DeepSeek profile")
    if live:
        if not os.environ.get(provider.KEY, "").strip():
            raise ValueError("Missing selected credential")
        adapter = product.create_adapter(cfg)
    else:
        example = "~~~python\nimport pandas as pd\nprint(pd.read_excel(" + repr(
            "./data/" + ds.CHALLENGE + "/" + proof["file"]) + ").shape)\n~~~"
        adapter = ScriptedModelAdapter([result_step(example.replace("~~~", chr(96)*3)),
                                        result_step("Workbook inspected. TERMINATE"),
                                        result_step("Offline workbook inspection complete.")])
    model = product.RecordingModel(adapter, MAX_REQUESTS, BLOCKED)
    run["calls"] = model.calls
    try:
        with TemporaryDirectory(dir=out) as tmp:
            folder = Path(tmp) / "source"
            expected = ds.stage(args.archive, args.question, folder)
            if (not all(proof[k] == v for k,v in expected.items()) or proof["uid"] != 65534
                    or proof["network_interfaces"] != ["lo"] or not proof["read_only_root"]
                    or proof["summary_method"] != "reflection_with_llm"):
                raise ValueError("Workbook audit mismatch")
            run.update(inputs=expected, prompt_sha256=proof["prompt_sha256"])
            shutil.copyfile(Path(__file__).with_name("dsbench_autogen_dialogue.py"), folder / "chat.py")
            shell = ds.SHELL.replace("/source/probe.py", "-u /source/chat.py")
            docker, name, cmd = isolated_command(folder, args.dependencies, shell)
            with (out / "executor.log").open("xb") as log:
                proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.PIPE,
                          stdout=asyncio.subprocess.PIPE, stderr=log, limit=2**20)
                try:
                    result = await asyncio.wait_for(dialogue(proc, model, proof, run), timeout=600)
                    proc.stdin.close()
                    if await asyncio.wait_for(proc.wait(), 30):
                        raise RuntimeError("Notebook did not exit normally")
                finally:
                    if proc.returncode is None:
                        proc.stdin.close()
                        await asyncio.to_thread(subprocess.run, docker+["rm","-f",name],capture_output=True,timeout=20)
                        await proc.wait()
        if not live and (not run["native"]["execution"] or run["native"]["execution"][0]["exit_code"] != 0):
            raise ValueError("Offline code execution failed")
        save(out/"prediction.json", dict(summary=result))
        run.update(status="delivered" if live else "checked")
    finally:
        save(out/"run.json",run)
        if live:
            await adapter._client.close()
    print(run["case"], run["status"], len(model.calls), "calls", len(run["native"]["execution"]), "executions")


def sources():
    return {p: ds.digest(Path(__file__).with_name(p+".py").read_bytes()) for p in
            ("dsbench_autogen", "dsbench_autogen_runtime", "dsbench_autogen_dialogue",
             "dsbench_autogen_trial", "official_data_sandbox", "interactive_worker", "personal_live")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("out", "dependencies", "archive", "probe"):
        parser.add_argument("--"+key,type=Path,required=True)
    parser.add_argument("--question",type=int,choices=ds.QUESTIONS,required=True)
    parser.add_argument("--check",type=Path)
    parser.add_argument("--deepseek",action="store_true")
    args = parser.parse_args()
    if args.deepseek != bool(args.check):
        parser.error("A live trial requires both --check and --deepseek")
    asyncio.run(launch(args))
