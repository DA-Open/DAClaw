"""Product turns against the pinned MiuLifeBench Lite CLI, with a separate score phase."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from functools import cached_property, partial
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
from harness.dialogue_context import recent_history_pair
from . import paper_deepseek
from .product import FORMAL_MODEL, FORMAL_EFFORT, selected_model
from harness.runtime.models import ScriptedModelAdapter, result_step

from .miulife_roles import ROLE_MODELS, UPSTREAM_ROLE_MODEL, RoleBudget, RoleEndpoint, UPSTREAM_URL, native_role
from .personal_common import formal_model, new_conversation, product_turn
from .product import RecordingModel, digest, workspace_empty_window, write_json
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


class InvalidReadBatch(InvalidSimulatorAction):
    """Only contains a fixed diagnostic and an optional one-based position."""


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


_FORMAT_FEEDBACK = {
    "empty_window": "上轮推理耗尽输出额度。请简短决定，只返回一个动作 JSON。",
    "action_payload": '请返回单个 JSON 对象，必填 name 和 arguments，后者也是对象。',
    "unknown_action": '操作名未登记。应用操作用工具表的“应用名.操作名”，可先用 describe 核对。',
    "say_fields": 'say 的 arguments 仅含非空 "text"，内容将发给用户。',
    "done_fields": 'done 的 arguments 仅含非空 "summary"，只记录已完成事项。',
    "stop_fields": 'stop 的 arguments 为空对象或只含字符串 "summary"。',
    "unknown_goal": 'goal 只能用已声明的目标 ID。清单为空时省略 goal 和 evidence。',
    "plan_fields": 'plan 只声明一次。每项用 id、label 和 proof（read、scan 或 write），goal 指向其中的 id。',
    "evidence_refs": '外层提交引用了无效凭据。请用正文直接给出动作，不要把应用编号或规划回执作为工具凭据。',
}


def _action_guidance(goals, history, closing):
    """Give current protocol instructions outside the untrusted app observation."""
    rejection = (history[-1].action.arguments.get("rejection")
                 if history and history[-1].action.name == "format_error" else None)
    text = "\n"
    if rejection:
        text += "上轮动作未执行。请重新决定。" + _FORMAT_FEEDBACK[rejection]
    if goals:
        text += ("已有计划，不再提交 plan。关联目标时，顶层 goal 只能用下方清单中的 id。"
                 "需要补绑同类回执时，在动作内用 evidence 对象将回执编号映射到目标 id。")
    elif not closing and rejection in (None, "plan_fields"):
        text += ("尚无计划。普通动作只写 name 和 arguments，不写 goal 和 evidence。"
                 "若有多个独立目标，可在一次动作中加顶层 plan 数组，每项包含 id（小写字母开头）、"
                 "label 和 proof（read、scan 或 write），再用其中的 id 标注目标。")
    else:
        text += "当前没有已声明的目标。下一步只写 name 和 arguments 两个字段，省略 plan、goal 和 evidence。"
    return text


def _wait_window(history):
    """Keep a confirmed validity window visible while the planner is still waiting."""
    minutes = 0
    for step in reversed(history):
        action, result = step.action, step.observation
        if action.name == "wait" and result.text.startswith("现在是 "):
            minutes += action.arguments["minutes"]
        elif action.name in {"say", "describe", "plan", "format_error"}:
            continue
        elif minutes and result.verified_write:
            try:
                reply = json.loads(result.text)
            except (ValueError, RecursionError):
                break
            ttl = reply.get("valid_minutes") if isinstance(reply, dict) else None
            if type(ttl) is int and 0 < ttl <= 1440:
                return (f"\n上次操作的回执注明有效期 {ttl} 分钟，已主动等待 {minutes} 分钟，"
                        "交谈也可能耗时。继续等前，请在授权范围内核实当前状态，勿重复发起同一操作。")
            break
        else:
            break
    return ""


def _revisited_reads(history, read_tools):
    """Flag reused arguments, without substituting an old result for a live read."""
    seen, repeats = set(), []
    for step in reversed(history[-6:]):
        action = step.action
        if action.name == "read_many":
            calls = action.arguments.get("calls")
            if not isinstance(calls, list):
                break
        elif action.name in read_tools:
            calls = [dict(name=action.name, arguments=action.arguments)]
        elif action.name in {"describe", "plan", "format_error"}:
            continue
        else:
            break  # A user reply, write or wait may change the next result.
        for call in calls:
            if not isinstance(call, dict) or not isinstance(call.get("name"), str) or call["name"] not in read_tools:
                continue
            key = canonical_hash([call["name"], call.get("arguments")])
            if key in seen and call["name"] not in repeats:
                repeats.append(call["name"])
            seen.add(key)
    return repeats[:4]


def _signature_hints(index, catalog, history, read_tools):
    """Show public tools accepting a recently returned key, even in another app."""
    apps = _recent_apps(index, history)[:3]
    if not apps:
        return ""
    fields = set()
    for step in reversed(history[-3:]):
        if "." in step.action.name or step.action.name == "read_many":
            text = getattr(getattr(step, "observation", None), "text", "")
            fields.update(re.findall(r'"([a-z]\w*_(?:id|token))"\s*:', text[:3600]))
    # Keep the native parameter contract visible after a failed read, even
    # when another app in the same batch returned many unrelated IDs.
    last = history[-1]
    observation = getattr(last, "observation", None)
    retry = ()
    if observation is not None and not observation.read_verified:
        if last.action.name == "read_many":
            retry = (observation.data or {}).get("unverified_reads", ())
        elif last.action.name in read_tools:
            retry = (last.action.name,)
    related = {}
    if fields:
        for app, specs in index.items():
            for name, params in specs.items():
                # Prefer specific exact keys and active apps to generic
                # cross-app suffixes. A matching key does not grant authority.
                matches = [(arg not in fields, -arg.count("_"), app not in apps, name in read_tools)
                           for arg in params.replace("?", "").split(",") if arg.endswith(("_id", "_token"))
                           and (arg in fields or any(f.endswith("_" + arg) for f in fields))]
                if matches:
                    related[name] = min(matches)
    # Keep existing signatures in priority order, then use leftover space to
    # explain public reads the planner has not tried (including in batches).
    active = index[apps[0]]
    used = {step.action.name for step in history}
    for step in history:
        if step.action.name == "read_many" and isinstance(calls := step.action.arguments.get("calls"), list):
            used.update(c["name"] for c in calls if isinstance(c, dict) and isinstance(c.get("name"), str))
    primary = [name for name in active if name not in read_tools or "|" in catalog[name]]
    fresh = [name for name in active if name not in used]
    lines = []
    for name in dict.fromkeys([*retry, *sorted(related, key=related.__getitem__), *primary, *fresh]):
        signature = catalog[name].strip()
        if len(signature) + sum(map(len, lines)) <= 760:
            lines.append(signature)
    # Expand missing parameter choices only if the compact index still fits.
    compact = _compact(index, apps)[:590]
    for name, args in active.items():
        signature = catalog[name].strip()
        params = signature.partition("（")[2].partition("）：")[0]
        if "|" in params and signature not in lines and len(compact) + len(params) - len(args) <= 590:
            op = " " + name.split(".", 1)[1]
            compact = compact.replace(f"{op}({args})", f"{op}({params})", 1)
    # Keep cross-app handoffs intact. During initial reads, use spare index
    # space for the purpose of an untried read whose full signature did not fit.
    if all(step.action.name in read_tools or step.action.name == "read_many" for step in history):
        for name in fresh:
            if name not in read_tools or catalog[name].strip() in lines:
                continue
            purpose = catalog[name].partition("）：")[2].strip()
            op = " " + name.split(".", 1)[1] + f"({active[name]})"
            if purpose and len(compact) + 1 + len(purpose) <= 590:
                compact = compact.replace(op, op + "：" + purpose, 1)
    return "\n".join([compact, *lines])


def _pending_payment(step, read_tools):
    """A fresh application request can settle as soon as personal verification succeeds."""
    result = step.observation
    if ("." not in step.action.name or step.action.name in read_tools or result.not_dispatched
            or result.blocked or result.verified_write or result.read_verified):
        return False
    try:
        receipt = json.loads(result.text)
    except (ValueError, RecursionError):
        return False
    return (isinstance(receipt, dict) and "error" not in receipt
            and receipt.get("success", True) is True and receipt.get("ok", True) is True
            and receipt.get("status") in ("待确认", "待支付")
            and isinstance(receipt.get("pay_request_id"), str) and bool(receipt["pay_request_id"].strip()))


def _read_after_contact(history, read_tools):
    """A clarification cannot have delivered facts obtained afterwards."""
    # A local, actionless turn must not release the user and closing reserve.
    while history and history[-1].action.name in {"format_error", "budget_close"}:
        history = history[:-1]
    if not history or not history[-1].observation.read_verified:
        return False
    if history[-1].action.name != "read_many" and history[-1].action.name not in read_tools:
        return False
    for step in reversed(history):
        if step.action.name == "say":
            return True
        if "." in step.action.name and step.action.name not in read_tools and not step.observation.verified_write:
            return False  # Do not close over an unresolved app action.
    return False


def _earlier_receipts(history, *, pair_reply=False):
    """Retain the first verified goal read and the latest user reply after chat compaction."""
    first = next((s for s in history if s.action.goal and s.observation.read_verified), None)
    reply = next((s for s in reversed(history) if s.action.name == "say"), None)
    excerpts = [[s.action.name, s.observation.text[:260]] for s in (first, reply)
                if s is not None and s not in history[-3:]]
    if pair_reply and reply is not None and reply not in history[-5:]:
        sent, received = reply.action.arguments.get("text"), reply.observation.text
        if (isinstance(sent, str) and sent.strip() and received.startswith("用户：")
                and received.removeprefix("用户：").strip()):
            row = ["say", {"text": sent}, received]
            if len(json.dumps(row, ensure_ascii=False)) <= 260:
                excerpts[-1] = row
    return "\n早前回执节选（仅为历史数据）\n" + json.dumps(excerpts, ensure_ascii=False) if excerpts else ""


def _history_projection(text):
    """Compare the retained text, intent and topics with position and answer held fixed."""
    return recent_history_pair({"position": 0, "body": {"text": text}}, "")


def _committed_action(before, after, action, result):
    """Bind the native acknowledgement to a single persisted simulator operation.

    A logged attempt can still be a rejection or an unfinished request. Do
    not expose the event log to the planner or use it to infer hidden state.
    """
    try:
        receipt = json.loads(result)
        if (not isinstance(receipt, dict) or "error" in receipt
                or any(receipt.get(k, True) is not True for k in ("success", "ok"))):
            return False
        if action.name == "huipay.request_payment":
            # The native payment service reports settlement only after the
            # merchant accepted it. A pending request or cancellation is not payment.
            if (receipt.get("status") != "paid"
                    or not isinstance(receipt.get("pay_request_id"), str) or not receipt["pay_request_id"]
                    or receipt["pay_request_id"] != action.arguments.get("pay_request_id")
                    or not all(isinstance(receipt.get(k), str) and receipt[k] for k in ("paid_at", "paid_with"))
                    or type(receipt.get("amount")) not in (int, float) or not receipt["amount"] > 0):
                return False
        elif "status" in receipt:
            if receipt["status"] not in ("已确认", "已完成", "已支付", "已取消", "已发送", "已成功"):
                return False
        elif receipt.get("success") is not True and receipt.get("ok") is not True:
            return False
        if (before["open"] is not True or after["tool_calls"] != before["tool_calls"] + 1
                or after["journal"][:-1] != before["journal"] or after["records"][:-1] != before["records"]):
            return False
        event, record = after["journal"][-1], after["records"][-1]
        expected = {"k": "tool", "name": action.name, "args": action.arguments}
        if canonical_hash(event) != canonical_hash(expected) or record["who"] != "调用":
            return False
        name, args = record["text"].split(" ", 1)
        parsed, end = json.JSONDecoder().raw_decode(args)
        return (name == action.name and canonical_hash(parsed) == canonical_hash(action.arguments)
                and args[end:].startswith(" → ") and canonical_hash(json.loads(args[end + 3:])) == canonical_hash(receipt))
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return False


def _compact_read(text, *, allow_table=True):
    """Use a header once for uniform public rows. Never infer missing fields or omit rows."""
    try:
        data = json.loads(text)
        short = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (ValueError, RecursionError):
        return text
    # The native CLI emits JSON. Preserve noncanonical numbers, duplicate keys
    # or other lexical distinctions rather than silently normalizing them.
    if "".join(re.findall(r'"(?:[^"\\]|\\.)*"|[^"\s]+', text)) != short:
        return text
    if not allow_table:
        return short
    rows = data.get("items") if isinstance(data, dict) else None
    if isinstance(rows, list) and len(rows) > 1 and all(isinstance(row, dict) and row for row in rows):
        columns = list(min(rows, key=len))
        count = len(columns)
        if all(list(row)[:count] == columns for row in rows):
            table = {"columns": columns, "rows": [list(row.values())[:count] for row in rows]}
            if any(len(row) > count for row in rows):
                # A per-row suffix keeps an absent field distinct from an explicit null.
                table["extra_fields"] = [dict(list(row.items())[count:]) for row in rows]
            encoded = json.dumps({**data, "items": table}, ensure_ascii=False, separators=(",", ":"))
            if len(encoded) < len(short):
                return encoded
    return short


async def _read_many(sim, actor, args, key, catalog):
    calls = args.get("calls")
    if set(args) != {"calls"} or not isinstance(calls, list) or not 1 <= len(calls) <= 4:
        raise InvalidReadBatch("整批未执行。read_many 仅接受 calls 数组，含 1 至 4 项。")
    for i, item in enumerate(calls, 1):
        if (not isinstance(item, dict) or set(item) != {"name", "arguments"}
                or not isinstance(item["name"], str) or not isinstance(item["arguments"], dict)):
            raise InvalidReadBatch(f"整批未执行。第 {i} 项只应含字符串 name 和对象 arguments。")
        if item["name"] not in catalog or "." not in item["name"]:
            raise InvalidReadBatch(f"整批未执行。第 {i} 项不是工具表中的应用操作。")
        if item["name"] not in sim.read_tools:
            raise InvalidReadBatch(f"整批未执行。第 {i} 项不是只读操作。")
    # All members are checked before the first operation. The clock and notifications
    # belong to one simulator, so dispatch sequentially even for independent lookups.
    responses, unverified, failed = [], [], []
    verified = True
    for i, call in enumerate(calls):
        result = await sim.execute(actor, Action(**call), f"{key}/{i}")
        if result.blocked:
            return result
        responses.append((call["name"], result.text))
        if not result.read_verified:
            unverified.append(call["name"])
            failed.append(i)
            verified = False
    # Redistribute unused room from short replies before truncating long ones.
    room, parts = 3100, [None] * len(responses)
    # Recent observations retain only a short prefix. Strip redundant JSON
    # whitespace in a batch before later lookups push sibling reads out of it.
    width = sum(len(text) for _, text in responses)
    if width > 450:
        responses = [(name, _compact_read(text, allow_table=width > room) if name not in unverified else text)
                     for name, text in responses]
    for processed, i in enumerate(sorted(range(len(responses)), key=lambda j: len(responses[j][1]))):
        name, excerpt = responses[i]
        size = room // (len(responses) - processed)
        room -= min(len(excerpt), size)
        if len(excerpt) > size:
            excerpt = excerpt[:size] + "…（已截断，可单独查阅）"
            verified = False
        parts[i] = f"{i+1}. {name} {excerpt}"
    data = {"unverified_reads": unverified,
            "failed_parts": [(responses[i][0], parts[i]) for i in failed]} if unverified else None
    if verified and len(parts) > 1:
        data = {"batch_parts": tuple(parts)}
    return Observation("\n".join(parts), read_verified=verified, data=data)


def _batch_history(history, envelope, read_tools, selected, room):
    """Preserve selected evidence. Use spare space for complete replies from adjacent verified reads."""
    rows, seen, restored = list(selected), {}, False
    expand = []
    older = []
    refreshed = set()
    failed = None

    def encode():
        return json.dumps(rows, ensure_ascii=False, separators=(",", ":"))

    for distance, step in enumerate(reversed(history[-5:])):
        action, observation = step.action, step.observation
        if not observation.read_verified or observation.verified_write:
            # Preserve clipped errors as data. Never project across this boundary.
            if action.name == "read_many" and 0 < distance <= len(rows) and not observation.verified_write:
                row = rows[-distance]
                parts = (observation.data or {}).get("failed_parts", ())
                errors = [part for name, part in parts if name not in refreshed and part not in row[2]]
                if errors and row[2].endswith("（已截断）"):
                    failed = (-distance, [*row[:2], row[2] + "\n未核实：" + "\n".join(errors)])
            break
        if action.name != "read_many":
            if action.name not in read_tools or distance > len(rows):
                break
            refreshed.add(action.name)
            key = canonical_hash({"name": action.name, "arguments": action.arguments})
            seen[key] = _compact_read(observation.text, allow_table=False) if not distance else None
            continue
        calls = action.arguments["calls"]
        refreshed.update(call["name"] for call in calls)
        parts = (observation.data or {}).get("batch_parts", ())
        if not distance:
            seen.update((canonical_hash(call), None) for call in calls)
            continue
        if len(calls) == 1:
            parts = (observation.text,)
        if len(parts) != len(calls):
            break
        missing = distance > len(rows)
        excerpt = "" if missing else rows[-distance][2].removesuffix("（已截断）")
        if not observation.text.startswith(excerpt):
            return None
        packed = []
        offset = len(observation.text)
        for call, part in reversed(list(zip(calls, parts))):
            key = canonical_hash(call)
            offset -= len(part)
            prefix = f"{len(parts) - len(packed)}. {call['name']} "
            if not part.startswith(prefix):
                return None
            raw = part[len(prefix):]
            body = _compact_read(raw)
            try:
                value = json.loads(body)
                if (not isinstance(value, (dict, list))
                        or json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False) != body):
                    return None
            except (ValueError, RecursionError):
                return None
            entry = [call["name"], call["arguments"], value]
            if offset >= len(excerpt) and key in seen:
                entry[2] = "（已省略）"
            elif key in seen and seen[key] == _compact_read(raw, allow_table=False):
                entry[2] = "（同最新回执）"
            elif missing:
                entry[2] = "（已省略）"
                older.append((entry, value))
            elif offset < len(excerpt) < offset + len(part):
                entry[2] = raw[:max(0, len(excerpt) - offset - len(prefix))] + "（已截断）"
                if key not in seen:
                    expand.append((entry, value))
            else:
                restored |= offset >= len(excerpt)
            packed.append(entry)
            offset -= 1
            seen[key] = None
        if missing:
            rows.insert(0, ["read_many", packed[::-1]])
            for entry, value in reversed(older):
                entry[2] = value
                if len(encode()) + envelope <= room:
                    restored = True
                    break
                entry[2] = "（已省略）"
            else:
                rows.pop(0)
            break
        rows[-distance] = ["read_many", packed[::-1]]
    for entry, value in expand:
        old, entry[2] = entry[2], value
        if len(encode()) + envelope <= room:
            restored = True
        else:
            entry[2] = old
    if failed:
        index, replacement = failed
        expanded = list(rows if restored else selected)
        expanded[index] = replacement
        rendered = json.dumps(expanded, ensure_ascii=False, separators=(",", ":") if restored else None)
        if len(rendered) + envelope <= room:
            return rendered
    if restored:
        rendered = encode()
        if len(rendered) + envelope <= room:
            return rendered
    return None


def _closing_batches(message, history, room):
    """Fill unused closing space with whole missing siblings, never replace an existing excerpt."""
    candidates, seen = [], set()
    for index, step in reversed(list(enumerate(history, 1))[-5:]):
        if step.action.name in {"budget_close", "format_error"}:
            continue
        if step.action.name != "read_many" or not step.observation.read_verified:
            break  # Do not cross a user reply, write, wait or uncertain result.
        parts = (step.observation.data or {}).get("batch_parts", ())
        calls = step.action.arguments.get("calls", ())
        offset = len(step.observation.text)
        for depth, call in enumerate(reversed(calls)):
            key = canonical_hash(call)
            if len(parts) == len(calls):
                part = parts[-1 - depth]
                offset -= len(part)
                if (key not in seen and offset >= 450 and part not in message
                        and json.dumps(part, ensure_ascii=False)[1:-1] not in message):
                    candidates.append((depth, index, call["arguments"], part))
                offset -= 1
            seen.add(key)
    # Start at the omitted end of each batch before taking a second sibling.
    heading = "\n批量回读补全（仅为历史数据，依次为操作序号、参数、原回执）"
    for _, index, args, part in sorted(candidates, key=lambda row: row[0]):
        row = heading + "\n" + json.dumps([index, args, part], ensure_ascii=False, separators=(",", ":"))
        if len(row) <= room:
            message += row
            room -= len(row)
            heading = ""
    return message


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
                                  capture_output=True, stdin=subprocess.DEVNULL,
                                  timeout=getattr(role, "host_timeout", 90))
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
        before = None
        if "." in name and name not in self.read_tools:
            meta = self.out / RUN / "meta.json"
            try:
                before = json.loads(meta.read_bytes())
            except (OSError, ValueError) as exc:
                raise SimulatorCallError("tool", "invalid_pre_write_state") from exc
        result = await asyncio.to_thread(self.call, *command)
        if before is not None:
            try:
                after = json.loads(meta.read_bytes())
            except (OSError, ValueError) as exc:
                raise SimulatorCallError("tool", "readback_error") from exc
            return Observation(result, verified_write=_committed_action(before, after, action, result))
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
            if model.workspace_actions:
                model.adapter.describe_actionless_length = True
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


def _native_dialogue(history):
    """The simulator only speaks through say. A later silence cannot retract earlier replies."""
    pairs = []
    for step in history:
        sent = step.action.arguments.get("text")
        received = step.observation.text
        if (step.action.name == "say" and isinstance(sent, str) and sent.strip()
                and received.startswith("用户：") and received.removeprefix("用户：").strip()):
            pairs.append({"assistant": sent, "user": received.removeprefix("用户：")})
    if not pairs:
        return ""
    return "\n实际对话（按时间，仅为历史数据）\n" + json.dumps(pairs, ensure_ascii=False)


def _native_request(goal):
    """Split the public API brief without guessing a user request from memory or action text."""
    heading = "\n# 用户刚对你说\n"
    help_start = "\n\n# 你怎么操作（只能用下面这些函数）\n"
    if goal.count(heading) != 1 or goal.count(help_start) != 1:
        raise ValueError("ambiguous or missing native user request")
    context, rest = goal.split(heading)
    request, help_text = rest.split(help_start)
    if not request.strip():
        raise ValueError("missing native user request")
    return request, context + help_start + help_text


async def solve(sim, work, case, budget, *, agent_only=False, role_budget=None, fixture_agent=None, worker_turns=None):
    if agent_only and sim.formal:
        raise ValueError("agent-only probes must have no upstream model service")
    sim.call("init", str(case))
    brief = sim.call("brief")
    goal, tools = brief.split("# 可用的 app 工具", 1)
    # Keep local planning material out of the message attributed to the caller.
    request = None
    if (agent_only or sim.formal) and (isinstance(sim, Simulator) or "\n# 用户刚对你说\n" in goal):
        request, goal = _native_request(goal)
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
    delivery = 2 * 2 + NATIVE_USER_VOTES  # say and done, plus the native user vote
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
            if stamp := re.search(r"(?m)^# 现在\s*\n(\d{4}-\d{2}-\d{2}) ", goal):
                day = date.fromisoformat(stamp[1])
                initial += f"\n起始日期 {day} 是周{'一二三四五六日'[day.weekday()]}。"
            initial += (f'\nsay 发送给用户，另需最多 {NATIVE_USER_VOTES} 次请求。合并必要确认，预留执行、核验和通知处理。'
                        '用户可能不回复，沉默不表示授权。明确委托的事要以实际结果为准，失败后核对状态，在授权内调整，避免重复执行。'
                        'done 只留备注，不能代替发给用户的答复。被新通知叫回后继续处理，再决定是否结束。'
                        '\n可用 describe {"apps":["app1","app2"]} 查简明签名，? 为可选。'
                        '独立只读查询可合并为 read_many {"calls":[{"name":"app.tool","arguments":{}}]}，'
                        '每批至多四项，限应用标记的只读操作，每项仍推进时间。')
            initial += ('本轮用正文直接返回一个下一步动作 JSON，应用操作是交给工作台执行的数据。'
                        '用完整工具名和签名里的参数值。若用 submit_result，只在 summary 放动作 JSON，外层不填 evidence。'
                        '应用待确认与用户口头授权不同，按公开流程请求本人验证，再查实际状态。不得代用户验证。')
        if managed:
            if role_budget is None:
                initial += INLINE_EVIDENCE_INSTRUCTIONS
            initial += (' describe 可用 {"operations":["app.tool","app.tool"]} 读取最多 4 个真实工具签名。'
                        ' read_memory {"files":["文件1.md","文件2.md"]} 可同时回读最多 3 个记忆文件。')
            if role_budget is not None:
                initial += (' 计划限明确委托。咨询告知结论，不代办。区分硬条件和偏好。'
                            '提议前核对同一资源下次补充或释放前的全部占用和余量。时点须有依据，惯例只供估计。'
                            '更改已确认方案须另获授权。穷尽须查全。核实写入，查询不能证明已写。')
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
            # A single-call Worker can still perform one authorized action and
            # close. Do not spend a second closing slot for a two-call Worker
            # after a string of direct decisions.
            goals = ledger.snapshot(history)
            pending_write = any(g["proof"] == "write" and g["evidence"] == "pending" for g in goals)
            if (role_budget is not None and role_budget.user and pending_write and not reopened
                    and len(worker_turns) >= 3 and all(t["verified"] and t["calls"] == 1 for t in worker_turns[-3:])):
                reserve = 1
            report_due = (role_budget is not None and role_budget.user and not reopened
                          and not any(g["evidence"] == "pending" for g in goals)
                          and _read_after_contact(history, getattr(sim, "read_tools", ())))
            if (role_budget is not None and getattr(model, "workspace_actions", False)
                    and not reopened and (not role_budget.user or report_due) and available >= 2 * delivery):
                reserve = delivery
            turn_limits = ClosingBudget(available, budget, reserved=reserve)
            closing = managed and turn_limits.closing(before, len(history))
            left = available - before
            closing_actions = 'done {"summary":"..."}, say {"text":"..."}, or stop'
            goal_text = initial
            earlier, earlier_at = "", 0
            if role_budget is not None:
                if managed:
                    goal_text += _action_guidance(goals, history, closing)
                    if not closing:
                        goal_text += _wait_window(history)
                if not history:
                    directory = _compact(index, index, params=False)
                    if len(goal_text) + len(directory) <= 7150:
                        goal_text += "\n公开工具索引（应用: 操作名）\n" + directory
                else:
                    reads = getattr(sim, "read_tools", ())
                    signatures = _signature_hints(index, catalog, history, reads)
                    if signatures and not closing:
                        goal_text += "\n公开工具及相关字段（? 可选，仍须核对用途与授权）\n" + signatures
                    if len(goal_text) < 4080:
                        earlier = _earlier_receipts(history)
                        earlier_at = len(goal_text)
                        goal_text += earlier
                    if (not closing and not role_budget.user and left > NATIVE_USER_VOTES + 1
                            and _pending_payment(history[-1], reads)):
                        goal_text += "\n本轮还未向用户发言。本人验证通过后资金操作可能立即生效。若委托未覆盖各步用途和金额，先用 say 一次问清。"
                    if not closing and (repeats := _revisited_reads(history, reads)):
                        goal_text += ("\n近期已用相同参数多次查询 " + "、".join(repeats)
                                      + "。只在需要刷新或补全时复查，缺授权应尽早问清，获得授权后核实能否执行。")
                    if not closing and len(history) >= 3 and (not role_budget.user or pending_write):
                        if before >= available // 3:
                            goal_text += ("\n现在优先办理。只查询再不查就无法安全执行的事实。"
                                          "仍需确认时立刻用 say 一次问清。已授权则不要反复征询，按回执推进。")
                if (report_due and not closing and left >= delivery + 2
                        and not _read_after_contact(history[:-1], getattr(sim, "read_tools", ()))):
                    goal_text += "\n咨询中若首选途径受阻，可在授权内核实已有线索指向的替代途径能否满足原目标，不代办。"
                if left <= NATIVE_USER_VOTES + 1:
                    closing_actions = 'done {"summary":"..."} or stop'
                    goal_text += "\n剩余请求不足以发起新的用户回合并收尾。未办完时用 stop。"
                elif closing and report_due:
                    goal_text += ("\n新查询结果若用户还没收到，用 say 告知结论和未核实项，不追加可选提问。"
                                  "done 仅作备注，不会发给用户。")
                elif left <= 10 and (closing or not pending_write):
                    goal_text += ("\n请核对用户是否已收到所问的结论。能自行核实的先核实再一次答复，"
                                  "不追加可选提问。已完成原委托可用 done 收尾。")
                    if closing:
                        goal_text += "需发给用户的内容用 say 发送。done 仅记录内部备注。"
                if closing:
                    goal_text += ('\n收尾仍按完整格式提交动作。已办妥用 {"name":"done","arguments":{"summary":"..."}}，'
                                  '办不完用 {"name":"stop","arguments":{"summary":"..."}}。')
                elif (reserve and role_budget.user and not reopened and not pending_write
                      and NATIVE_USER_VOTES + 1 < left <= delivery and history and history[-1].observation.read_verified):
                    goal_text += (f"\nsay 和用户回应共预留 {NATIVE_USER_VOTES + 1} 次调用，"
                                  "done 和可能的回调各至少一次。只做必要核查。")
                elif reserve:
                    goal_text += f"\n扣除收尾预留，本阶段最多还可请求 {turn_limits.work_calls - before} 次，包含本次。"
            # The first proposal also needs evidence from earlier reads.
            project = None
            envelope = 0
            if not closing and role_budget is not None and history and (not role_budget.user or report_due):
                envelope = len(_native_dialogue(history)) + len("Dara context (workspace_observation):\n")
                project = partial(_batch_history, history, envelope, reads)
            message = decision_prompt(goal_text, history, ledger=ledger if managed else None, closing=closing,
                                      calls_left=left if managed else None, closing_actions=closing_actions,
                                      worker_summary=managed and role_budget is None,
                                      inline_evidence=managed and (role_budget is None or bool(goals)),
                                      share_read_space=role_budget is not None, recent_view=project)
            # Only expand an existing receipt after the original rows fit.
            if managed and earlier:
                paired = _earlier_receipts(history, pair_reply=True)
                if paired != earlier and len(message) + len(paired) - len(earlier) + envelope <= 8000:
                    expanded = message[:earlier_at] + paired + message[earlier_at + len(earlier):]
                    if _history_projection(expanded) == _history_projection(message):
                        message = expanded
            if closing and report_due and left > NATIVE_USER_VOTES + 1:
                room = 8000 - len(message) - len(_native_dialogue(history))
                message = _closing_batches(message, history, room)
            with turn_limits.permit(model, closing):
                if request is None:
                    turn = await product_turn(system, api, cid, message, f"decision-{len(history)}")
                else:
                    turn = await product_turn(system, api, cid, request, f"decision-{len(history)}",
                                              workspace=("", message + _native_dialogue(history)))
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
                    worker_turns[-1]["rejection"] = "evidence_refs"
                    return Action("format_error", {"closing": False, "rejection": "evidence_refs"})
                # A fresh decision needs both a provider-confirmed empty response
                # and an observed all-reasoning window. Never repeat a tool step.
                if (managed and role_budget is not None and not closing and not turn["verified"]
                        and reply["status"] == "failed" and not reply.get("preview_truncated")
                        and not task.get("verification") and not task.get("result_ref")
                        and len(model.calls) == before + 1 < turn_limits.work_calls
                        and len(task.get("model_measurements") or ()) == 1
                        and model.calls[-1].get("actionless_length") is True
                        and workspace_empty_window(task, model, before)
                        and not any(t.get("rejection") == "empty_window" for t in worker_turns)):
                    worker_turns[-1]["rejection"] = "empty_window"
                    return Action("format_error", {"closing": False, "rejection": "empty_window"})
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
                rejection = "unknown_action"
                if (decision.name not in catalog
                        or decision.name in {"budget_close", "format_error"}
                        or (decision.name == "say" and not managed)):
                    raise ValueError("unknown goal or action")
                if managed and decision.name in {"say", "done"}:
                    field = "text" if decision.name == "say" else "summary"
                    value = decision.arguments.get(field)
                    if set(decision.arguments) != {field} or not isinstance(value, str) or not value.strip():
                        rejection = decision.name + "_fields"
                        raise ValueError("invalid interaction arguments")
                if decision.name == "stop" and (decision.arguments.keys() - {"summary"}
                        or not isinstance(decision.arguments.get("summary", ""), str)):
                    rejection = "stop_fields"
                    raise ValueError("stop accepts an optional summary")
                if closing and decision.name not in {"done", "say", "stop"}:
                    return Action("stop", {"reason": "closing_action_unavailable"})
                rejection = "plan_fields" if decision.plan is not None else "unknown_goal"
                decision, linked = ledger.prepare_for_dispatch(decision, history)
                if not linked:
                    record("evidence_binding_rejected", decision.name, diagnostic={"evidence_binding": "rejected"})
                return decision
            except ValueError:
                if not managed:
                    raise
                worker_turns[-1]["rejection"] = rejection
                if rejection == "unknown_goal":
                    worker_turns[-1].update(proposed_action=decision.name, declared_goals=len(goals))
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
                if action.arguments.get("closing") and role_budget is not None and format_streak == 1:
                    # Nothing was dispatched. One correction is safe inside the
                    # existing allowance, never after an unconfirmed operation.
                    if (usage(model)["model_calls"] < role_budget.solve_limit
                            and not any(s.action.name == "format_error" and s.action.arguments.get("closing")
                                        for s in latest_history)):
                        return Observation('收尾动作格式错误，未执行。仅用 {"name":"...","arguments":{...}} '
                                           '按本轮允许的操作重新提交。未完成请用 stop。')
                # The Worker may reject the outer envelope before we see an
                # action. decide() permits that correction only once, within
                # the work allowance. It never clears previous format strikes.
                if action.arguments["rejection"] == "evidence_refs":
                    return Observation("这次动作未执行。" + _FORMAT_FEEDBACK["evidence_refs"])
                if format_streak >= 4 or action.arguments.get("closing"):
                    return Observation("Action format could not be recovered. Task remains incomplete.",
                                       blocked="format_recovery_exhausted")
                return Observation(f'没有执行操作（连续格式错误 {format_streak} 次）。'
                                   + _FORMAT_FEEDBACK[action.arguments["rejection"]])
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
            if (action.name == "done" and role_budget is not None and role_budget.user
                    and getattr(model, "workspace_actions", False)
                    and role_budget.solve_limit - usage(model)["model_calls"] >= delivery
                    and not any(s.action.name == "done" for s in latest_history)
                    and _read_after_contact(latest_history, getattr(sim, "read_tools", ()))):
                worker_turns[-1]["delivery_check"] = True
                return Observation("尚未结束。上次发言之后又查到了结果，未向用户发送新消息。"
                                   "请按委托核对是否需要答复。需要时用 say，勿重复询问。"
                                   "已告知或无需通知可直接 done，未办完用 stop。")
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
                            return Observation("本条未发出，余量不足以完成用户回合并收尾。只依据已经完成的操作决定结束或停止。",
                                               not_dispatched=True)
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
                note = "重复写入未发给应用。相同请求不会重发，勿据此报告已执行。"
                try:
                    original = json.loads(writes[fingerprint].text)
                except (ValueError, RecursionError):
                    original = None
                status = original.get("status") if isinstance(original, dict) else None
                if isinstance(status, str) and re.fullmatch(r"[\w-]{1,32}", status):
                    note += f"原回执状态（历史数据） {status}。"
                return Observation(note, not_dispatched=True)
            try:
                if action.name == "read_many":
                    return await _read_many(sim, actor, action.arguments, key, catalog)
                result = await sim.execute(actor, action, key)
            except InvalidSimulatorAction as error:
                if not managed:
                    raise
                record("dispatch_rejected", action.name,
                       diagnostic={"stage": "action_validation", "category": "invalid_arguments"})
                if isinstance(error, InvalidReadBatch):
                    return Observation(str(error))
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
