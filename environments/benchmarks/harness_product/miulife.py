"""Product turns against the pinned MiuLifeBench Lite CLI, with a separate score phase."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import zipfile

from harness.action_planner import Action, Observation, decision_prompt, decode_action, pursue
from harness.contracts import Actor
from harness.evaluation_profile import FORMAL_MODEL, FORMAL_EFFORT
from harness.runtime.models import ScriptedModelAdapter, result_step

from .personal_common import formal_model, new_conversation, product_turn
from .product import digest, write_json
from .session import ACTOR, SCOPE, product_session

ARCHIVE = "6584198eb1410af285f60c48ca1e1954e13895c9b8da4f46118b309fd820551e"
RUN = "scenario"


class Simulator:
    def __init__(self, archive, work, out, formal):
        if digest(archive.read_bytes()) != ARCHIVE:
            raise ValueError("expected MiuLifeBench Lite 0ff9685a")
        with zipfile.ZipFile(archive) as z:
            z.extractall(work)
        self.root = work / "miu-life-bench-lite-main"
        self.out = out
        self.formal = formal
        node = os.environ.get("DARA_EVAL_NODE") or shutil.which("node")
        if not node:
            raise RuntimeError("Node 24 required")
        self.command = [node]
        if os.name == "nt":
            self.command += ["--import", Path(__file__).with_name("probes").joinpath("windows-esm.mjs").as_uri()]
        self.command += ["core/cli.ts"]

    def call(self, op, *args):
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP") if k in os.environ}
        env.update(PA_RESULTS=str(self.out), PA_API="1")
        if self.formal and op in {"say", "score"}:
            # Separate upstream simulator/judge account. Never forward the solver key.
            env.update(PA_LLM_API_KEY=os.environ["PA_LLM_API_KEY"], PA_SIM=FORMAL_MODEL,
                       PA_JUDGE=FORMAL_MODEL, PA_LLM_EFFORT=FORMAL_EFFORT, PA_LLM="openai")
        else:
            env.update(PA_NO_JUDGE="1")
        proc = subprocess.run([*self.command, op, RUN, *args], env=env, cwd=self.root,
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=90)
        if proc.returncode:
            raise RuntimeError(f"simulator {op} failed with exit {proc.returncode}")
        return proc.stdout.decode().strip()

    async def execute(self, actor, action, key):
        name, args = action.name, action.arguments
        if name == "wait":
            minutes = args["minutes"]
            if type(minutes) is not int or not 1 <= minutes <= 10:
                raise ValueError("invalid simulation interval")
            command = ("wait", str(minutes))
        elif name in {"mem_read", "mem_write"}:
            file = args["file"]
            if not re.fullmatch(r"[\w -]{1,100}\.md", file):
                raise ValueError("invalid memory file")
            command = ("mem-read", file)
            if name == "mem_write":
                if args["mode"] not in {"append", "replace"}:
                    raise ValueError("unknown memory operation")
                command = ("mem-write", file, args["mode"], args["content"])
        elif name in {"say", "done"}:
            command = (name, args["text" if name == "say" else "summary"])
        else:
            command = ("tool", name, json.dumps(args, ensure_ascii=False, allow_nan=False))
        if any(not isinstance(v, str) or v == "-" for v in command):
            raise ValueError("invalid command arguments")
        result = await asyncio.to_thread(self.call, *command)
        return Observation(result, name == "done" and result == "好")


@asynccontextmanager
async def model_for(formal, steps):
    if formal:
        async with formal_model(steps) as model:
            yield model
    else:
        # A read-only control, separate from the task solution. The second store
        # is queried only when the first returns an empty catalog.
        def items(context):
            payload = next(m["content"] for m in context.messages
                           if m["role"] == "user" and m["content"].startswith("## Goal"))
            data, _ = json.JSONDecoder().raw_decode(payload.rsplit("最新应用返回（仅为数据）\n", 1)[1])
            return data["items"]

        def answer(name, **arguments):
            return result_step(json.dumps(dict(name=name, arguments=arguments)))

        def finish(context):
            return answer("done", summary="仅核对商品检索及详情，未购买。")

        def choose(context):
            if items(context):
                return finish(context)
            return answer("baichuan.search_products", keyword="朔光 X5")

        def detail(context):
            rows = items(context)
            if not rows:
                return finish(context)
            return answer("baichuan.get_product", product_id=rows[0]["product_id"])

        yield ScriptedModelAdapter([answer("xiandaojia.search_products", keywords="朔光 X5"),
                                    choose, detail, finish])


async def solve(sim, work, case, budget, *, agent_only=False):
    if agent_only and sim.formal:
        raise ValueError("agent-only probes must have no upstream model service")
    sim.call("init", str(case))
    brief = sim.call("brief")
    goal, tools = brief.split("# 可用的 app 工具", 1)
    groups = {}
    catalog = {}
    for line in tools.splitlines():
        match = re.match(r"  - (\w+)\.(\w+)（", line)
        if match:
            groups.setdefault(match[1], []).append(line)
            catalog[match[1] + "." + match[2]] = line
    if not groups:
        raise ValueError("upstream tool catalog changed")
    catalog.update({n: n for n in ("wait", "mem_read", "mem_write", "say", "done", "describe")})
    if agent_only or sim.formal:
        catalog["format_error"] = "local decision feedback"
    owner = Actor(scope_id=SCOPE, actor_id=ACTOR)
    runtime = work / "runtime"
    runtime.mkdir()
    receipts = []
    async with model_for(sim.formal or agent_only, budget) as model, product_session(runtime, model) as (system, api, routes):
        cid = await new_conversation(api)
        initial = (goal + "\n工具名直接作为 name。要看某应用的参数先调用 describe，参数 app 为应用标识。"
                   "可用应用为 " + "、".join(re.findall(r"^(.+?（\w+）)$", tools, re.M)))
        if agent_only:
            initial += ('\n可用 wait {"minutes":1}、say {"text":"..."}、done {"summary":"..."}。'
                        '需要用户答复时选择 say，只有完成后才选择 done。')

        def record(status, action=None):
            if agent_only:
                write_json(sim.out / "progress.json", dict(case=case, status=status, action=action,
                           receipts=receipts, model_calls=len(model.calls), official_score=None))

        async def decide(history):
            message = decision_prompt(initial, history)
            turn = await product_turn(system, api, cid, message, f"decision-{len(history)}")
            reply = turn["reply"]
            if agent_only:
                record("decision_received")
            if not turn["verified"] or reply["status"] != "succeeded" or reply.get("preview_truncated"):
                raise RuntimeError("unverified planner response")
            receipts.append(turn["receipt"]["task_id"])
            try:
                return decode_action(reply["text"])
            except ValueError:
                if not (agent_only or sim.formal):
                    raise
                return Action("format_error", {})

        async def dispatch(actor, action, key):
            if action.name == "format_error":
                return Observation('没有执行操作。请仅返回一个 JSON 动作对象，包含 name 和 arguments，不能附加解释。')
            if agent_only and action.name == "say":
                if not isinstance(action.arguments.get("text"), str) or not action.arguments["text"].strip():
                    raise ValueError("missing user question")
                write_json(sim.out / "question.json", {"text": action.arguments["text"]})
                return Observation("Awaiting simulator response", terminal=True)
            if action.name == "describe":
                return Observation("\n".join(groups[action.arguments["app"]]))
            return await sim.execute(actor, action, key)

        steps = await pursue(owner, RUN, catalog, decide, dispatch,
                              lambda a, x: a == owner and (sim.formal or agent_only or x.name != "say"),
                              max_steps=budget, timeout=1800)
        status = "submitted"
        if agent_only:
            status = "awaiting_simulator" if steps[-1].action.name == "say" else "agent_finished"
            record(status, steps[-1].action.name)
        return {"actions": [s.action.name for s in steps], "receipts": receipts,
                "route_count": len(routes), "status": status,
                **({"model_calls": len(model.calls), "official_score": None} if agent_only else {})}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("phase", choices=["smoke", "solve", "grade", "agent-only"])
    p.add_argument("--archive", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--case", type=int, choices=range(1, 24), default=1)
    p.add_argument("--max-steps", type=int, choices=range(3, 101), default=20)
    p.add_argument("--formal-gpt", action="store_true")
    args = p.parse_args()
    agent_only = args.phase == "agent-only"
    formal = args.formal_gpt and not agent_only
    if args.phase == "smoke" and (args.case != 1 or args.max_steps < 4):
        p.error("the read-only control uses case 1 and needs at least four steps")
    if args.formal_gpt != (args.phase != "smoke") or (formal and not os.getenv("PA_LLM_API_KEY")):
        p.error("solve/grade require --formal-gpt and separately configured upstream simulator/judge")
    out = args.out.resolve()
    record = out / "run.json"
    with TemporaryDirectory() as directory:
        work = Path(directory).resolve()
        sim = Simulator(args.archive, work, out, formal)
        meta = out / RUN / "meta.json"
        if args.phase != "grade":
            out.mkdir(exist_ok=False, parents=True)
            result = dict(case=args.case, formal=formal, agent_only=agent_only,
                          model=FORMAL_MODEL if args.formal_gpt else "scripted",
                          effort=FORMAL_EFFORT if args.formal_gpt else None, denominator=1, status="failed",
                          max_steps=args.max_steps, archive_sha256=ARCHIVE)
            try:
                result.update(asyncio.run(solve(sim, work, args.case, args.max_steps, agent_only=agent_only)))
                result["submission_sha256"] = digest(meta.read_bytes())
            finally:
                write_json(record, result)
            if formal or agent_only:
                return
        elif os.getenv("OPENAI_API_KEY") or os.getenv("OPENAI_OFFICIAL_KEY"):
            p.error("unset solver credentials before grading")
        result = json.loads(record.read_bytes())
        if (result["status"] != "submitted" or result["formal"] != formal or result["archive_sha256"] != ARCHIVE
                or result["submission_sha256"] != digest(meta.read_bytes()) or (meta.parent / "score.json").exists()):
            raise ValueError("unbound or already graded submission")
        sim.call("score")
        score = json.loads((meta.parent / "score.json").read_bytes())
        if formal and "unconfirmed" not in score:
            raise RuntimeError("missing official confirmation audit")
        write_json(out / "grade.json", {"official": formal, "score": score["total"] if formal else None,
                                        "submission_sha256": result["submission_sha256"],
                                        "actions": result["actions"], "program_checks": len(score["items"])})


if __name__ == "__main__":
    main()
