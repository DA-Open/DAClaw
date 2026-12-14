"""Offline tau2-bench text smoke, isolated from daily product credentials."""
from __future__ import annotations

import asyncio
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from .personal_common import new_conversation, post_fact, product_turn
from .session import product_session


REVISION = "d92229001ad574251e4696545abcae1e74c3edaf"
ARCHIVE_SHA = "869004d026a93bce954027b23dc9f36dbae0b6b0ddfa78725fbe168df5ab265e"
ARCHIVE_BYTES = 118_531_358
_NATIVE = "extended_tau2_native.py"
_ORDER_PATTERN = re.compile(r"#W[0-9]{5,10}")


def _json(path):
    return json.loads(path.read_bytes())


def inspect_source(root):
    archive = root / "source.zip"
    if archive.stat().st_size != ARCHIVE_BYTES:
        raise ValueError("unexpected tau2 source archive length")
    with archive.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != ARCHIVE_SHA:
            raise ValueError("unexpected tau2 source archive")
    upstream = root / "upstream-text"
    manifest = _json(upstream / "data" / "tau2" / "benchmarks" / "text.json")
    counts = {}
    for domain, pin in manifest["task_subsets"].items():
        file = upstream / "data" / "tau2" / "task_subsets" / (pin["name"] + ".json")
        if sha256(file.read_bytes()).hexdigest() != pin["sha256"]:
            raise ValueError(f"official task subset digest mismatch: {domain}")
        counts[domain] = len(_json(file)["task_ids"])
    return {"data_revision": REVISION, "archive_sha256": ARCHIVE_SHA, "license": "MIT",
            "official_frame": manifest["benchmark_version"], "frame_revision": manifest["revision"],
            "cell_count": len(manifest["cells"]), "tasks_per_domain": counts,
            "trial_count": sum(counts[cell["domain"]] for cell in manifest["cells"]),
            "mode": manifest["mode"]}


def _tool_result(ctx, name):
    matches = [m for m in ctx.messages if m.get("role") == "tool" and m.get("name") == name]
    if not matches or matches[-1].get("is_error"):
        raise RuntimeError(f"daily product tool missing or rejected: {name}")
    status, _, rest = matches[-1]["content"].partition("\n")
    if status != "status: succeeded":
        raise ValueError(f"daily product tool returned an unexpected status: {name}")
    return json.loads(rest.split("\n", 1)[0])


async def product_bridge(out, receipt):
    order_id, status = receipt["order_id"], receipt["status"]
    if not _ORDER_PATTERN.fullmatch(order_id) or not isinstance(status, str) or not status.isalpha():
        raise ValueError("invalid synthetic order receipt")
    fact = f"The simulated order {order_id} is {status}."
    question = f"What is the verified status of simulated order {order_id}?"

    def first(ctx):
        order, = _ORDER_PATTERN.findall(ctx.goal)
        return tool_step(("dialogue.search_facts", {"query": order}))

    def second(ctx):
        match, = _tool_result(ctx, "dialogue.search_facts")
        return tool_step(("dialogue.read_fact", {"ref": match["ref"]}))

    def answer(ctx):
        receipt = _tool_result(ctx, "dialogue.read_fact")
        if receipt["evidence"] != "confirmed_fact":
            raise ValueError("status is not an authorized daily fact")
        return result_step(receipt["text"])

    with TemporaryDirectory(prefix="dara-tau2-") as temp:
        model = ScriptedModelAdapter([first, second, answer])
        async with product_session(Path(temp).resolve(), model) as (system, api, routes):
            await post_fact(api, fact, summary=f"Verified simulated order {order_id}")
            cid = await new_conversation(api, "tau2 synthetic fixture")
            result = await product_turn(system, api, cid, question, "tau2-confirmed-order")
            result["product_routes"] = list(routes)
    if not result["verified"] or result["reply"]["text"] != fact:
        raise ValueError("daily product failed to return the verified synthetic order status")
    (out / "product.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    reply = out / "product-reply.txt"
    reply.write_text(result["reply"]["text"], encoding="utf-8")
    return result, reply


def _venv_python(out):
    explicit = os.environ.get("DARA_TAU2_PYTHON")
    if explicit:
        binary = Path(explicit)
    elif os.name == "nt":
        binary = out.parent / "extended-tau2-venv312" / "Scripts" / "python.exe"
    else:
        binary = out.parent / "extended-tau2-venv312" / "bin" / "python"
    if not binary.is_absolute() or not binary.is_file():
        raise ValueError("set DARA_TAU2_PYTHON to the absolute executable of the locked tau2 text environment")
    return binary


async def _native(binary, upstream, out, *flags):
    path = out.with_suffix(".log")
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR") if k in os.environ}
    with TemporaryDirectory(prefix="tau2-native-offline-") as temp, path.open("wb") as log:
        native = Path(__file__).with_name(_NATIVE)
        process = await asyncio.to_thread(subprocess.run, [
            str(binary), "-I", "-B", "-X", "utf8", str(native), str(upstream), str(out), *map(str, flags),
        ], cwd=temp, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, timeout=90, check=False)
    if process.returncode or not out.is_file():
        raise RuntimeError(f"native tau2 fixture failed. See {path.name}")
    return _json(out)


async def run(dataset, data, out, *, action, limit, native_options=None):
    if dataset not in {"tau2", "tau2-bench"}:
        raise ValueError("unknown tau2 benchmark key")
    if type(limit) is not int or limit < 1:
        raise ValueError("tau2 limit must be positive")
    if action == "formal" and native_options is not None:
        from .extended_tau2_live import run_text

        return await run_text(data, out / "native", **native_options)
    receipt = inspect_source(data)
    if action == "inspect":
        return receipt | {"status": "inspected"}
    if action == "formal":
        return receipt | {"status": "blocked", "reason": "Supply explicit agent and user callbacks via native_options. "
                          "An independent judge callback is required for semantic or NL reward components."}
    if action != "smoke":
        raise ValueError("unsupported tau2 action")
    binary = _venv_python(out.resolve())
    upstream = (data / "upstream-text").resolve()
    native = await _native(binary, upstream, out / "native-control.json")
    negative = await _native(binary, upstream, out / "native-declined.json", "--decline")
    if native["native_reward"] != 1 or negative["native_reward"] != 0 or negative["native_receipt"] is not None:
        raise ValueError("native environment did not distinguish approved and declined actions")
    product, reply = await product_bridge(out, native["native_receipt"])
    handoff = await _native(binary, upstream, out / "native-product-handoff.json", "--handoff", reply)
    if handoff["native_reward"] != 1 or handoff["native_receipt"] != native["native_receipt"]:
        raise ValueError("product receipt did not match independent official execution")
    if not any(msg.get("role") == "assistant" and msg.get("content") == product["reply"]["text"]
               for msg in handoff["simulation"]["messages"]):
        raise ValueError("official trajectory is missing the exact product reply")
    return receipt | {"status": "smoke_only", "daily_product_verified": product["verified"],
                      "daily_product_tool_calls": product["task"]["usage"]["tool_calls"],
                      "native_control_tool_calls": native["native_calls"],
                      "native_declined_tool_calls": negative["native_calls"],
                      "native_handoff_tool_calls": handoff["native_calls"],
                      "native_env_rewards": [native["native_reward"], negative["native_reward"], handoff["native_reward"]],
                      "native_cases": 1, "official_dara_score": None}
