"""Product turns against the pinned MiuLifeBench Lite CLI, with a separate score phase."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import cached_property
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
import zipfile

from harness.action_planner import (
    INLINE_EVIDENCE_INSTRUCTIONS, Action, ClosingBudget, GoalLedger, Observation, PlanningBudgetExhausted,
    decision_prompt, decode_action, pursue,
)
from harness.contracts import Actor, canonical_hash
from harness.cross_app import Unconfirmed
from . import paper_deepseek
from .product import FORMAL_MODEL, FORMAL_EFFORT, selected_model
from harness.runtime.models import ScriptedModelAdapter, result_step

from .miulife_roles import ROLE_MODELS, UPSTREAM_ROLE_MODEL, RoleBudget, RoleEndpoint, UPSTREAM_URL, native_role
from .personal_common import formal_model, new_conversation, product_turn
from .product import RecordingModel, digest, write_json
from .session import ACTOR, SCOPE, product_session

ARCHIVE = "6584198eb1410af285f60c48ca1e1954e13895c9b8da4f46118b309fd820551e"
RUN = "scenario"
NATIVE_USER_REPLIES = 6  # core/cli.ts
NATIVE_USER_VOTES = 3  # eval/usersim.ts


class SimulatorCallError(RuntimeError):
    def __init__(self, operation, category, returncode=None):
        super().__init__(f"simulator {operation}: {category}")
        self.diagnostic = {"operation": operation, "category": category, "returncode": returncode}


class InvalidSimulatorAction(ValueError):
    """An instruction rejected before starting a simulator process."""


def _tool_index(groups):
    """Build a compact catalogue solely from public simulator signatures."""
    index = {}
    for app, lines in groups.items():
        specs = {}
        for line in lines:
            name, _, args = line.strip().removeprefix("- ").partition("（")
            params = re.findall(r"(?:^|；)\s*(\w+\??):", args.partition("）：")[0])
            specs[name] = ",".join(params)
        index[app] = specs
    return index


def _compact(index, apps, *, params=True):
    return "\n".join(app + ": " + " ".join(
        name.split(".", 1)[1] + (f"({args})" if params else "") for name, args in index[app].items())
        for app in apps)


def _recent_apps(index, history):
    apps = []
    for step in reversed(history):
        action = step.action
        names = [action.name]
        if action.name == "describe":
            names = action.arguments.get("apps") or action.arguments.get("operations") or [action.arguments.get("app")]
        elif action.name == "read_many":
            calls = action.arguments.get("calls")
            names = [r.get("name") for r in calls if isinstance(r, dict)] if isinstance(calls, list) else []
        for name in names if isinstance(names, list) else ():
            app = name.partition(".")[0] if isinstance(name, str) else ""
            if app in index and app not in apps:
                apps.append(app)
    return apps


async def _read_many(sim, actor, args, key, catalog):
    calls = args.get("calls")
    if (set(args) != {"calls"} or not isinstance(calls, list) or not 1 <= len(calls) <= 4
            or any(not isinstance(item, dict) or set(item) != {"name", "arguments"}
                   or not isinstance(item["name"], str) or item["name"] not in catalog
                   or "." not in item["name"] or item["name"] not in sim.read_tools
                   or not isinstance(item["arguments"], dict) for item in calls)):
        raise InvalidSimulatorAction("invalid read batch")
    # All members are checked before the first operation. The clock and notifications
    # belong to one simulator, so dispatch sequentially even for independent lookups.
    parts = []
    verified = True
    for i, call in enumerate(calls):
        result = await sim.execute(actor, Action(**call), f"{key}/{i}")
        if result.blocked:
            return result
        size = 3100 // len(calls)
        excerpt = result.text
        if len(excerpt) > size:
            excerpt = excerpt[:size] + "…（已截断，可单独查阅）"
            verified = False
        parts.append(f"{i+1}. {call['name']} {excerpt}")
        verified = verified and result.read_verified
    return Observation("\n".join(parts), read_verified=verified)


@dataclass(frozen=True)
class LoopbackRole:
    base_url: str
    model: str

    def __post_init__(self):
        url = urlsplit(self.base_url)
        if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1"} or url.port is None
                or url.username is not None or url.password is not None or url.path.rstrip("/") != "/v1"
                or url.query or url.fragment or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,120}", self.model)):
            raise ValueError("expected an explicit numeric loopback /v1 service and model for this role")

    def environment(self, operation):
        return {"PA_LLM": "openai", "PA_LLM_BASE_URL": self.base_url, "PA_LLM_API_KEY": "loopback-only",
                "PA_LLM_EFFORT": "", ("PA_SIM" if operation == "say" else "PA_JUDGE"): self.model}


class Simulator:
    def __init__(self, archive, work, out, formal, *, user_role=None, judge_role=None):
        if digest(archive.read_bytes()) != ARCHIVE:
            raise ValueError("expected MiuLifeBench Lite 0ff9685a")
        with zipfile.ZipFile(archive) as z:
            z.extractall(work)
        self.root = work / "miu-life-bench-lite-main"
        self.out = out
        self.formal = formal
        self.user_role = user_role
        self.judge_role = judge_role
        node = os.environ.get("DARA_EVAL_NODE") or shutil.which("node")
        if not node:
            raise RuntimeError("Node 24 required")
        self.command = [node]
        if os.name == "nt":
            self.command += ["--import", Path(__file__).with_name("probes").joinpath("windows-esm.mjs").as_uri()]
        self.command += ["core/cli.ts"]

    @cached_property
    def read_tools(self):
        # Query public tool effects in a fresh world without a case or any role credentials.
        # A renewable quote is a read even when the simulator issues it a new ID.
        script = ('import {buildWorld,T0} from "./core/build-world.ts";'
                  'console.log(JSON.stringify(buildWorld({start:T0}).tools.map(t=>[t.name,t.effect])))')
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP") if k in os.environ}
        output = subprocess.check_output([*self.command[:-1], "--input-type=module", "-e", script],
                                         env=env, cwd=self.root, stdin=subprocess.DEVNULL, timeout=30)
        tools = json.loads(output)
        if (not tools or len(dict(tools)) != len(tools)
                or any(not isinstance(name, str) or effect not in ("read", "write") for name, effect in tools)):
            raise ValueError("invalid native tool effects")
        return frozenset(name for name, effect in tools if effect == "read")

    def call(self, op, *args):
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP") if k in os.environ}
        env.update(PA_RESULTS=str(self.out), PA_API="1")
        role = getattr(self, {"say": "user_role", "score": "judge_role"}[op], None) if op in {"say", "score"} else None
        if role is not None:
            env.update(role.environment(op))
        elif self.formal and op in {"say", "score"}:
            # Separate upstream simulator/judge account. Never forward the solver key.
            env.update(PA_LLM_API_KEY=os.environ["PA_LLM_API_KEY"], PA_SIM=FORMAL_MODEL,
                       PA_JUDGE=FORMAL_MODEL, PA_LLM_EFFORT=FORMAL_EFFORT, PA_LLM="openai")
        else:
            env.update(PA_NO_JUDGE="1")
        try:
            proc = subprocess.run([*self.command, op, RUN, *args], env=env, cwd=self.root,
                                  capture_output=True, stdin=subprocess.DEVNULL, timeout=90)
        except subprocess.TimeoutExpired as error:
            raise SimulatorCallError(op, "timeout") from error
        except OSError as error:
            raise SimulatorCallError(op, "launch_error") from error
        if proc.returncode:
            raise SimulatorCallError(op, "nonzero_exit", proc.returncode)
        try:
            return proc.stdout.decode().strip()
        except UnicodeError as error:
            raise SimulatorCallError(op, "invalid_stdout") from error

    @staticmethod
    def command_for(action):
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
        return command

    async def execute(self, actor, action, key):
        try:
            command = self.command_for(action)
        except (KeyError, ValueError, TypeError) as error:
            raise InvalidSimulatorAction("invalid simulator arguments") from error
        name = action.name
        memory_path = None
        expected = None
        if name in {"mem_read", "mem_write"}:
            memory = self.out / RUN / "memory"
            memory_path = memory / action.arguments["file"]
            if memory_path.resolve().parent != memory.resolve() or memory_path.is_symlink():
                raise InvalidSimulatorAction("invalid simulated memory location")
        if name == "mem_write":
            _, _, mode, content = command
            expected = (content.strip() + "\n").encode()
            if mode == "append":
                try:
                    before = memory_path.read_bytes() if memory_path.is_file() else b""
                except OSError as error:
                    raise InvalidSimulatorAction("cannot read the pre-write memory state") from error
                expected = before + b"\n" + expected
        result = await asyncio.to_thread(self.call, *command)
        if name == "done":
            if result != "好":
                return Observation(result)
            try:
                metadata = json.loads((self.out / RUN / "meta.json").read_bytes())
            except (OSError, ValueError) as error:
                raise SimulatorCallError("done", "invalid_completion_state") from error
            return (Observation(result, terminal=True) if isinstance(metadata, dict) and metadata.get("open") is False else
                    Observation("Native completion could not be verified.", blocked="completion_unconfirmed"))
        if memory_path is not None:
            try:
                current = memory_path.read_bytes() if memory_path.is_file() else None
            except OSError as error:
                raise SimulatorCallError(command[0], "readback_error") from error
            if name == "mem_write":
                if result == "已记录" and current == expected:
                    return Observation(result, verified_write=True)
                return Observation("Native memory write could not be verified.", blocked="memory_write_unconfirmed")
            try:
                verified = current is not None and current.decode().strip() == result
            except UnicodeError:
                verified = False
            return Observation(result, read_verified=verified)
        if "." in name and name in self.read_tools:
            try:
                data = json.loads(result)
            except ValueError:
                return Observation(result)
            verified = isinstance(data, (dict, list)) and not (isinstance(data, dict) and (
                "error" in data or data.get("success") is False or data.get("status") in ("error", "failed")))
            return Observation(result, read_verified=verified)
        return Observation(result)


@asynccontextmanager
async def model_for(formal, steps):
    if formal:
        async with formal_model(steps, workspace_actions=True) as model:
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


@asynccontextmanager
async def _solve_model(formal, budget, fixture_agent):
    if fixture_agent is not None:
        yield RecordingModel(fixture_agent, budget, ())
    else:
        async with model_for(formal, budget) as model:
            yield model


async def solve(sim, work, case, budget, *, agent_only=False, role_budget=None, fixture_agent=None, worker_turns=None):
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
    index = _tool_index(groups)
    catalog.update({n: n for n in ("wait", "mem_read", "mem_write", "say", "done", "describe")})
    if role_budget is not None:
        catalog["read_many"] = "independent public app reads"
    managed = agent_only or sim.formal
    if managed:
        catalog.update({name: "local planning" for name in ("plan", "stop", "budget_close", "format_error", "read_memory")})
    owner = Actor(scope_id=SCOPE, actor_id=ACTOR)
    runtime = work / "runtime"
    runtime.mkdir()
    receipts = []
    worker_turns = [] if worker_turns is None else worker_turns
    ledger = GoalLedger()
    latest_history = ()
    writes = {}
    limits = ClosingBudget(budget, budget, reserved=1 if budget >= 8 else 2)
    attempted = []
    format_streak = 0
    last_diagnostic = {}
    measurements = []
    def usage(model):
        return role_budget.evidence() if role_budget is not None else {"model_calls": len(model.calls)}

    async with (_solve_model(sim.formal or agent_only, budget, fixture_agent) as model,
                product_session(runtime, model) as (system, api, routes)):
        if role_budget is not None:
            role_budget.agent_calls = lambda: len(model.calls)
        cid = await new_conversation(api)
        initial = (goal + "\n完整工具名 app.tool 作为 name，参数不明可用 describe，参数 app 为应用标识。"
                   "可用应用为 " + "、".join(re.findall(r"^(.+?（\w+）)$", tools, re.M)))
        if agent_only:
            initial += ('\n可用 wait {"minutes":1}、say {"text":"..."}、done {"summary":"..."}。'
                        '需要用户答复时选择 say，只有完成后才选择 done。')
        if role_budget is not None:
            initial += (f'\nsay 发送给用户，另需最多 {NATIVE_USER_VOTES} 次请求。合并必要确认，预留执行、核验和通知处理。'
                        '用户可能不回复，沉默不表示授权。明确委托的事要以实际结果为准，失败后核对状态，在授权内调整，避免重复执行。'
                        'done 只留备注，不能代替发给用户的答复。被新通知叫回后继续处理，再决定是否结束。'
                        '\n可用 describe {"apps":["app1","app2"]} 查简明签名，? 为可选。'
                        '独立只读查询可合并为 read_many {"calls":[{"name":"app.tool","arguments":{}}]}，'
                        '每批至多四项，限应用标记的只读操作，每项仍推进时间。')
            initial += ('本轮只提交下一步动作。用 submit_result 时将动作 JSON 字符串写入 summary。'
                        '应用的业务编号和本地规划编号不能用作 submit_result.evidence。')
        if managed:
            initial += INLINE_EVIDENCE_INSTRUCTIONS
            initial += (' describe 可用 {"operations":["app.tool","app.tool"]} 读取最多 4 个真实工具签名。'
                        ' read_memory {"files":["文件1.md","文件2.md"]} 可同时回读最多 3 个记忆文件。')
            if role_budget is not None:
                initial += ' Use say for a user-facing answer or question. Use done to close, or stop without submitting.'
            else:
                initial += ' Close with done, say to request a necessary reply, or stop without submitting.'

        def record(status, action=None, stop_reason=None, diagnostic=None):
            if status == "decision_received":
                last_diagnostic.clear()
            if diagnostic is not None:
                last_diagnostic.update(diagnostic)
            if agent_only:
                write_json(sim.out / "progress.json", dict(case=case, status=status, action=action,
                           stop_reason=stop_reason, completed=status == "agent_finished",
                           receipts=receipts, worker_turns=worker_turns, official_score=None, diagnostic=last_diagnostic,
                           model_measurements=measurements, **usage(model)))

        async def decide(history):
            nonlocal latest_history
            latest_history = history
            before = len(model.calls)
            available = role_budget.solve_limit - role_budget.user if role_budget is not None else budget
            if managed and before >= available:
                return Action("stop", {"reason": "shared_model_budget_exhausted"} if role_budget else {})
            reopened = any(s.action.name == "done" and s.observation.text.startswith("还没结束。") for s in history)
            reserve = 2 if role_budget is not None and not reopened and available >= 8 else limits.reserved
            # Leave room for two Worker turns (say, done) plus the native user
            # vote. Keep at least half the budget for work and never auto-send.
            delivery = 2 * 2 + NATIVE_USER_VOTES
            if (role_budget is not None and getattr(model, "workspace_actions", False)
                    and not reopened and not role_budget.user and available >= 2 * delivery):
                reserve = delivery
            turn_limits = ClosingBudget(available, budget, reserved=reserve)
            closing = managed and turn_limits.closing(before, len(history))
            left = available - before
            closing_actions = 'done {"summary":"..."}, say {"text":"..."}, or stop'
            goal_text = initial
            if role_budget is not None:
                if not history:
                    directory = _compact(index, index, params=False)
                    if len(goal_text) + len(directory) <= 7150:
                        goal_text += "\n公开工具索引（应用: 操作名）\n" + directory
                else:
                    signatures = _compact(index, _recent_apps(index, history)[:3])
                    if signatures:
                        goal_text += "\n最近使用的应用签名（? 可选）\n" + signatures[:1150]
                if left <= NATIVE_USER_VOTES + 1:
                    closing_actions = 'done {"summary":"..."} or stop'
                    goal_text += "\n剩余请求不足以发起新的用户回合并收尾。未办完时用 stop。"
                elif left <= 10:
                    goal_text += "\n请现在核对用户是否已收到必要信息。避免非必要查询，按实际完成情况尽早收尾。"
                    if closing:
                        goal_text += "需发给用户的内容用 say 发送。done 仅记录内部备注。"
            message = decision_prompt(goal_text, history, ledger=ledger if managed else None, closing=closing,
                                      calls_left=left if managed else None, closing_actions=closing_actions,
                                      worker_summary=managed, inline_evidence=managed)
            with turn_limits.permit(model, closing):
                turn = await product_turn(system, api, cid, message, f"decision-{len(history)}")
            task_id = turn["receipt"]["task_id"]
            task = turn["task"]
            receipts.append(task_id)
            worker_turns.append({"task_id": task_id, "requested_capability": task.get("requested_capability"),
                                 "effective_capability": task.get("effective_capability"),
                                 "verified": turn["verified"], "calls": len(model.calls) - before})
            failed_ids = []
            if not turn["verified"]:
                failed_ids = [
                    ck["id"] for v in task.get("verification", ()) for ck in v["checks"] if ck["status"] == "failed"]
            reply = turn["reply"]
            if agent_only:
                measurements.extend(task.get("model_measurements", ()))
                record("decision_received", diagnostic={
                    "prompt_chars": len(message), "verified": turn["verified"], "reply_status": reply["status"],
                    "preview_truncated": bool(reply.get("preview_truncated")), "task_error": task["error"],
                })
            if not turn["verified"] or reply["status"] != "succeeded" or reply.get("preview_truncated"):
                # Only a rejected proposal can be reconsidered. Never retry a
                # simulator dispatch or use the contents of a failed reply.
                if (managed and getattr(model, "workspace_actions", False) and not closing
                        and len(model.calls) < turn_limits.work_calls
                        and failed_ids == ["evidence_refs"]
                        and (task["error"] or {}).get("code") == "verification_failed"
                        and not any(s.action.name == "format_error" and s.action.arguments.get("rejection") == "evidence_refs"
                                    for s in history)):
                    return Action("format_error", {"closing": False, "rejection": "evidence_refs"})
                if (managed and not closing and turn_limits.work_calls < available
                        and len(model.calls) >= turn_limits.work_calls
                        and (task["error"] or {}).get("code") == "model_error"):
                    return Action("budget_close", {})
                if managed:
                    return Action("stop", {"reason": "unverified_worker_decision"})
                raise RuntimeError("unverified planner response")
            rejection = "action_payload"
            try:
                decision = decode_action(reply["text"], planned=managed, worker_summary=managed, inline_evidence=managed)
                rejection = "action_schema_or_scope"
                if (decision.name not in catalog
                        or decision.name in {"budget_close", "format_error"}
                        or (decision.name == "say" and not managed)):
                    raise ValueError("unknown goal or action")
                if managed and decision.name in {"say", "done"}:
                    field = "text" if decision.name == "say" else "summary"
                    value = decision.arguments.get(field)
                    if set(decision.arguments) != {field} or not isinstance(value, str) or not value.strip():
                        raise ValueError("invalid interaction arguments")
                if decision.name == "stop" and (decision.arguments.keys() - {"summary"}
                        or not isinstance(decision.arguments.get("summary", ""), str)):
                    raise ValueError("stop accepts an optional summary")
                if closing and decision.name not in {"done", "say", "stop"}:
                    return Action("stop", {"reason": "closing_action_unavailable"})
                decision, linked = ledger.prepare_for_dispatch(decision, history)
                if not linked:
                    record("evidence_binding_rejected", decision.name, diagnostic={"evidence_binding": "rejected"})
                return decision
            except ValueError:
                if not managed:
                    raise
                return Action("format_error", {"closing": closing, "rejection": rejection})

        async def dispatch(actor, action, key):
            nonlocal format_streak
            attempted.append(action.name)
            if agent_only:
                record("dispatching", action.name)
            if action.name == "format_error":
                format_streak += 1
                record("format_rejected", action.name, diagnostic={
                    "stage": "decision_format", "consecutive_rejections": format_streak,
                    "rejection": action.arguments["rejection"],
                })
                if format_streak >= 4 or action.arguments.get("closing"):
                    return Observation("Action format could not be recovered. Task remains incomplete.",
                                       blocked="format_recovery_exhausted")
                if action.arguments["rejection"] == "evidence_refs":
                    return Observation("这次动作未执行。提交时引用了无效凭据。请重新提交动作，应用内编号不属于本轮工具回执。")
                return Observation(f'没有执行操作（连续格式错误 {format_streak} 次）。'
                                   + ('请直接返回一个 JSON 动作对象，只包含工具名、参数和可选的目标、证据字段。'
                                      if action.arguments["rejection"] == "action_payload"
                                      else '请使用工具表中的名称和参数。已记录的目标 ID 可放在 goal 中。'))
            if action.name != "budget_close":
                format_streak = 0
            if action.name == "budget_close":
                return Observation("Working allowance reached. Use the reserved closing turn.")
            if action.name == "plan":
                try:
                    ledger.declare(action.arguments)
                except ValueError as exc:
                    return Observation(str(exc))
                return Observation("Plan recorded. Each goal needs its own tool evidence.")
            if action.name == "stop" or (action.name == "done" and ledger.pending(latest_history)):
                reason = action.arguments.get("reason") if action.name == "stop" else None
                if reason not in ("closing_action_unavailable", "unverified_worker_decision", "shared_model_budget_exhausted"):
                    reason = "goals_pending" if ledger.pending(latest_history) else "closed_without_submission"
                if isinstance(action.arguments.get("summary"), str):
                    record("stopped", action.name, diagnostic={"partial_summary": action.arguments["summary"][:600]})
                return Observation("Stopped without submitting.", blocked=reason)
            if agent_only and action.name == "say":
                if not isinstance(action.arguments.get("text"), str) or not action.arguments["text"].strip():
                    raise ValueError("missing user question")
                if getattr(sim, "user_role", None) is None:
                    write_json(sim.out / "question.json", {"text": action.arguments["text"]})
                    return Observation("Awaiting simulator response. Task remains incomplete.", blocked="awaiting_simulator")
                if role_budget is not None:
                    meta = json.loads((sim.out / RUN / "meta.json").read_bytes())
                    remaining = role_budget.solve_limit - usage(model)["model_calls"]
                    if meta["user_turns"] < NATIVE_USER_REPLIES and remaining <= NATIVE_USER_VOTES:
                        if remaining > 0 and role_budget.solve_limit >= 8:
                            return Observation("本条未发出，余量不足以完成用户回合并收尾。只依据已经完成的操作决定结束或停止。")
                        return Observation("用户回合所需预算不足。", blocked="shared_model_budget_exhausted")
            if action.name == "describe":
                if "apps" in action.arguments:
                    apps = action.arguments["apps"]
                    if (set(action.arguments) != {"apps"} or not isinstance(apps, list) or not 1 <= len(apps) <= 3
                            or any(not isinstance(a, str) or a not in index for a in apps)):
                        return Observation("请提供一至三个应用标识。")
                    return Observation(_compact(index, dict.fromkeys(apps)))
                operations = action.arguments.get("operations")
                if "operations" in action.arguments:
                    if (set(action.arguments) != {"operations"} or not isinstance(operations, list)
                            or not 1 <= len(operations) <= 4
                            or any(not isinstance(name, str) or name not in catalog or "." not in name
                                   for name in operations)):
                        return Observation("请提供至多 4 个工具表中的完整工具名。")
                    return Observation("\n".join(catalog[name] for name in dict.fromkeys(operations))[:3200])
                app = action.arguments.get("app")
                if not isinstance(app, str) or app not in groups:
                    return Observation("Choose one of the available applications.")
                entries = groups[app]
                tool = action.arguments.get("tool")
                if isinstance(tool, str):
                    return Observation("\n".join(line for line in entries if line.lstrip().startswith(f"- {tool}（"))
                                       or "Unknown tool in the selected app.")
                text = "\n".join(entries)
                if len(text) > 3200:
                    return Observation("Tool names. Call describe with app and one full tool name:\n"
                                       + "\n".join(line.partition("（")[0].strip() for line in entries))
                return Observation(text)
            if action.name == "read_memory":
                files = action.arguments.get("files")
                if (set(action.arguments) != {"files"} or not isinstance(files, list) or not 1 <= len(files) <= 3
                        or any(not isinstance(file, str) or not re.fullmatch(r"[\w -]{1,100}\.md", file) for file in files)):
                    return Observation("请提供 1 到 3 个已知记忆文件名。")
                results = await asyncio.gather(*(sim.execute(actor, Action("mem_read", {"file": file}), key)
                                                 for file in dict.fromkeys(files)), return_exceptions=True)
                if any(isinstance(result, BaseException) or result.blocked for result in results):
                    return Observation("记忆回读未得到可靠回执。", blocked="memory_read_unconfirmed")
                observed = {file: result.text for file, result in zip(dict.fromkeys(files), results)}
                body = json.dumps(observed, ensure_ascii=False)
                if len(body) > 3200:
                    return Observation("记忆批量回读过长，请读取较少的文件。")
                return Observation(body, read_verified=all(result.read_verified for result in results))
            mutation = managed and (action.name == "mem_write" or (
                "." in action.name and action.name not in getattr(sim, "read_tools", ())))
            fingerprint = canonical_hash([actor.account_id, action.name, action.arguments])
            if mutation and fingerprint in writes:
                return Observation("Repeated write suppressed. Review the preceding result before planning.")
            try:
                if action.name == "read_many":
                    return await _read_many(sim, actor, action.arguments, key, catalog)
                result = await sim.execute(actor, action, key)
            except InvalidSimulatorAction:
                if not managed:
                    raise
                record("dispatch_rejected", action.name,
                       diagnostic={"stage": "action_validation", "category": "invalid_arguments"})
                return Observation("No simulator operation ran. Check the tool argument names, types and limits.")
            except SimulatorCallError as error:
                if not agent_only:
                    raise
                record("dispatch_failed", action.name, diagnostic={"stage": "simulator", **error.diagnostic})
                return Observation("Simulator execution could not be confirmed. Task remains incomplete.",
                                   blocked="shared_model_budget_exhausted" if role_budget and role_budget.denied
                                   else "simulator_dispatch_unconfirmed")
            if agent_only and role_budget is None and action.name == "say" and result.text == "（用户没有回话。）":
                write_json(sim.out / "question.json", {"text": action.arguments["text"]})
                return Observation(result.text, blocked="awaiting_simulator")
            if (action.name == "done" and result.text.startswith("还没结束。")
                    and managed and (usage(model)["model_calls"] >= role_budget.solve_limit if role_budget
                                     else limits.closing(len(model.calls), len(attempted) - 1))):
                return Observation(result.text, blocked="awaiting_followup")
            if mutation:
                writes[fingerprint] = result
            if agent_only:
                record("observation_received", action.name, diagnostic={"observation_chars": len(result.text)})
            return result

        try:
            steps = await pursue(owner, RUN, catalog, decide, dispatch,
                                  lambda a, x: a == owner and (sim.formal or agent_only or x.name != "say"),
                                  max_steps=budget, timeout=1800)
            last = steps[-1]
            latest_history = steps
            action, reason = last.action.name, last.observation.blocked
        except (Unconfirmed, PlanningBudgetExhausted, TimeoutError) as error:
            if not agent_only:
                raise
            action = attempted[-1] if attempted else None
            if isinstance(error, Unconfirmed):
                reason = "operation_unconfirmed"
            elif isinstance(error, PlanningBudgetExhausted):
                reason = "step_budget_exhausted"
            else:
                reason = "planner_timeout"
            record("planner_stopped", action, diagnostic={"stage": "planner", "category": reason})
        status = "incomplete" if reason else "submitted"
        if agent_only:
            if not reason:
                status = "agent_finished"
            record(status, action, reason)
        return {"actions": attempted, "receipts": receipts, "worker_turns": worker_turns,
                "route_count": len(routes), "status": status,
                "stop_reason": reason, "completed": not reason, "goals": ledger.snapshot(latest_history),
                **({**usage(model), "official_score": None, "diagnostic": last_diagnostic,
                    "model_measurements": measurements}
                   if agent_only else {})}


def _closed_state(out, case):
    world = out / RUN
    meta = world / "meta.json"
    memory = world / "memory"
    if any(path.resolve() != path for path in (world, meta, memory)):
        raise ValueError("invalid MiuLife state path")
    files = {"meta.json": meta.read_bytes()}
    state = json.loads(files["meta.json"])
    if not isinstance(state, dict) or state.get("open") is not False or state.get("case") != str(case):
        raise ValueError("MiuLife state is open or for a different case")
    for file in sorted(memory.iterdir()):
        if not file.is_file() or file.is_symlink() or file.suffix != ".md":
            raise ValueError("unexpected MiuLife memory entry")
        files[f"memory/{file.name}"] = file.read_bytes()
    return files, canonical_hash({name: digest(data) for name, data in files.items()})


async def run_variant(archive, out, case, max_calls, *, variant, user, judge_reserve=0, fixture_agent=None):
    """Submit a closed native run through the product Worker. Grading is a separate command."""
    if type(case) is not int or case not in range(1, 24) or not 3 <= max_calls <= 100:
        raise ValueError("invalid MiuLife case or call cap")
    if variant == "loopback_test" and not isinstance(fixture_agent, ScriptedModelAdapter):
        raise ValueError("loopback tests require an explicit fixture Agent")
    if variant != "loopback_test" and fixture_agent is not None:
        raise ValueError("fixture Agent is only supported for loopback tests")
    user.validate(variant)
    if (variant == paper_deepseek.VARIANT) != (selected_model() == paper_deepseek.MODEL):
        raise ValueError("mismatched DeepSeek solver and role selection")
    archive, out = archive.resolve(), out.resolve()
    budget = RoleBudget(max_calls, judge_reserve, attempt_log=out / "native-user-attempts.txt")
    out.mkdir(parents=True, exist_ok=False)
    report = {"suite": "miulife", "task": str(case), "case": case, "archive_sha256": ARCHIVE,
              "model": "scripted" if fixture_agent is not None else selected_model(),
              "reasoning_effort": None if fixture_agent is not None else FORMAL_EFFORT,
              "variant": variant, "simulation_model": ROLE_MODELS.get(variant, UPSTREAM_ROLE_MODEL),
              "status": "failed", "completed": False, "leaderboard": False, "worker_turns": []}
    try:
        with TemporaryDirectory() as directory, native_role(user, variant, "user", budget) as user_role:
            work = Path(directory).resolve()
            sim = Simulator(archive, work, out, False, user_role=user_role)
            report.update(await solve(sim, work, case, max_calls, agent_only=True,
                                      role_budget=budget, fixture_agent=fixture_agent, worker_turns=report["worker_turns"]))
            if budget.model_mismatch:
                report.update(status="incomplete", completed=False, stop_reason="user_model_mismatch")
            elif report["status"] == "agent_finished":
                try:
                    _, report["submission_sha256"] = _closed_state(out, case)
                except (OSError, ValueError):
                    report.update(status="incomplete", completed=False, stop_reason="invalid_native_state")
                else:
                    report.update(status="submitted", product_worker=True)
    finally:
        report.update(budget.evidence())
        write_json(out / "run.json", report)
    return report


async def grade_submission(archive, out, case, *, judge, variant):
    """Replay a bound state with the pinned rubric, conversation judge and authorization audit."""
    archive, out = archive.resolve(), out.resolve()
    judge.validate(variant)
    submission = json.loads((out / "run.json").read_bytes())
    if (not isinstance(submission, dict) or submission.get("status") != "submitted" or submission.get("completed") is not True
            or submission.get("suite") != "miulife" or submission.get("case") != case
            or submission.get("variant") != variant or submission.get("archive_sha256") != ARCHIVE
            or not isinstance(submission.get("model_calls_by_role"), dict)):
        raise ValueError("unbound MiuLife submission")
    files, sha256 = _closed_state(out, case)
    if submission.get("submission_sha256") != sha256:
        raise ValueError("MiuLife submission state changed")
    native_out = out / "native-grade"
    budget = RoleBudget(submission.get("max_model_calls"), submission.get("judge_reserve"),
                        used=submission["model_calls_by_role"], attempt_log=native_out / "native-judge-attempts.txt")
    user_log = out / "native-user-attempts.txt"
    user_attempts = user_log.read_bytes().splitlines() if user_log.exists() else []
    if (submission.get("model_calls") != budget.evidence()["model_calls"]
            or user_attempts != [b"user"] * budget.user):
        raise ValueError("MiuLife submission usage changed")
    native_out.mkdir(exist_ok=False)
    report = {"suite": "miulife", "task": str(case), "variant": variant, "submission_sha256": sha256,
              "graded": False, "leaderboard": False, "judge": "miulife-native-0ff9685a",
              "judge_model": ROLE_MODELS.get(variant, UPSTREAM_ROLE_MODEL)}
    try:
        with TemporaryDirectory() as directory, native_role(judge, variant, "judge", budget) as judge_role:
            work = Path(directory).resolve()
            isolated = work / "grading"
            (isolated / RUN / "memory").mkdir(parents=True)
            for name, data in files.items():
                (isolated / RUN / name).write_bytes(data)
            sim = Simulator(archive, work, isolated, False, judge_role=judge_role)
            try:
                await asyncio.to_thread(sim.call, "score")
            except SimulatorCallError as error:
                report.update(stop_reason="shared_model_budget_exhausted" if budget.denied else "native_score_unconfirmed",
                              diagnostic=error.diagnostic)
            else:
                if budget.model_mismatch:
                    report.update(stop_reason="judge_model_mismatch")
                    return report
                score_path = isolated / RUN / "score.json"
                score = json.loads(score_path.read_bytes())
                if (not isinstance(score, dict) or score.get("case") != str(case) or type(score.get("pass")) is not bool
                        or type(score.get("total")) is not int or not 0 <= score["total"] <= 100
                        or any(not isinstance(score.get(key), list) for key in ("items", "judged", "unconfirmed"))):
                    raise ValueError("incomplete MiuLife native score")
                evidence = []
                for name in ("score.json", "judge.json", "confirm-audit.json"):
                    path = isolated / RUN / name
                    if path.is_file():
                        shutil.copyfile(path, native_out / name)
                        evidence.append(f"native-grade/{name}")
                report.update(graded=True, passed=score["pass"], native_score=score["total"],
                              score_sha256=digest(score_path.read_bytes()), native_evidence=evidence)
    finally:
        if budget.model_mismatch:
            report.update(graded=False, stop_reason="judge_model_mismatch")
        report.update(budget.evidence())
        write_json(out / "grade.json", report)
    return report


def main():
    p = argparse.ArgumentParser()
    p.add_argument("phase", choices=["smoke", "solve", "grade", "agent-only", "native-solve", "native-grade"])
    p.add_argument("--archive", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--case", type=int, choices=range(1, 24), default=1)
    p.add_argument("--max-steps", type=int, choices=range(3, 101), default=20)
    p.add_argument("--formal-gpt", action="store_true")
    p.add_argument("--variant", choices=("upstream_default", "same_model_low"), default="upstream_default")
    p.add_argument("--judge-reserve", type=int, default=0)
    p.add_argument("--sim-loopback", nargs=2, metavar=("BASE_URL", "MODEL"))
    p.add_argument("--judge-loopback", nargs=2, metavar=("BASE_URL", "MODEL"))
    args = p.parse_args()
    if args.phase in {"native-solve", "native-grade"}:
        key_name = "DARA_EVAL_MIULIFE_USER_KEY" if args.phase == "native-solve" else "DARA_EVAL_MIULIFE_JUDGE_KEY"
        if not args.formal_gpt or args.sim_loopback or args.judge_loopback or not os.getenv(key_name):
            p.error(f"native phases require --formal-gpt and an independent {key_name}")
        endpoint = RoleEndpoint(UPSTREAM_URL, os.environ[key_name])
        if args.phase == "native-solve":
            asyncio.run(run_variant(args.archive, args.out, args.case, args.max_steps, variant=args.variant,
                                    user=endpoint, judge_reserve=args.judge_reserve))
        else:
            asyncio.run(grade_submission(args.archive, args.out, args.case, variant=args.variant, judge=endpoint))
        return
    agent_only = args.phase == "agent-only"
    formal = args.formal_gpt and not agent_only
    if args.phase == "smoke" and (args.case != 1 or args.max_steps < 4):
        p.error("the read-only control uses case 1 and needs at least four steps")
    user_role = LoopbackRole(*args.sim_loopback) if args.sim_loopback else None
    judge_role = LoopbackRole(*args.judge_loopback) if args.judge_loopback else None
    if (user_role and args.phase not in {"agent-only", "solve"}) or (judge_role and args.phase != "grade"):
        p.error("configure native user and judge roles on their own phases")
    local_role = judge_role if args.phase == "grade" else user_role
    if args.formal_gpt != (args.phase != "smoke") or (formal and not local_role and not os.getenv("PA_LLM_API_KEY")):
        p.error("solve/grade require --formal-gpt and separately configured upstream simulator/judge")
    out = args.out.resolve()
    record = out / "run.json"
    with TemporaryDirectory() as directory:
        work = Path(directory).resolve()
        sim = Simulator(args.archive, work, out, formal, user_role=user_role, judge_role=judge_role)
        meta = out / RUN / "meta.json"
        if args.phase != "grade":
            out.mkdir(exist_ok=False, parents=True)
            result = dict(case=args.case, formal=formal, agent_only=agent_only,
                          model=FORMAL_MODEL if args.formal_gpt else "scripted",
                          effort=FORMAL_EFFORT if args.formal_gpt else None, denominator=1, status="failed",
                          max_steps=args.max_steps, archive_sha256=ARCHIVE, worker_turns=[])
            if user_role:
                result["simulation_model"] = user_role.model
            try:
                result.update(asyncio.run(solve(sim, work, args.case, args.max_steps, agent_only=agent_only,
                                                worker_turns=result["worker_turns"])))
                if result["status"] == "submitted":
                    result["submission_sha256"] = digest(meta.read_bytes())
            finally:
                write_json(record, result)
            if formal or agent_only:
                return
        elif os.getenv("OPENAI_API_KEY") or os.getenv("OPENAI_OFFICIAL_KEY"):
            p.error("unset solver credentials before grading")
        result = json.loads(record.read_bytes())
        if (result["status"] != "submitted" or result["case"] != args.case or result["formal"] != formal
                or result["archive_sha256"] != ARCHIVE
                or result["submission_sha256"] != digest(meta.read_bytes()) or (meta.parent / "score.json").exists()):
            raise ValueError("unbound or already graded submission")
        sim.call("score")
        score = json.loads((meta.parent / "score.json").read_bytes())
        if formal and "unconfirmed" not in score:
            raise RuntimeError("missing official confirmation audit")
        official = formal and judge_role is None and "simulation_model" not in result
        summary = {"official": official, "score": score["total"] if official else None,
                   "submission_sha256": result["submission_sha256"], "actions": result["actions"],
                   "program_checks": len(score["items"])}
        if formal and not official:
            summary.update(independent_score=score["total"], judge_model=judge_role.model if judge_role else FORMAL_MODEL)
            if "simulation_model" in result:
                summary["simulation_model"] = result["simulation_model"]
        write_json(out / "grade.json", summary)


if __name__ == "__main__":
    main()
