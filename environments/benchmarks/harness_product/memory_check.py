"""Offline acceptance of the normal dialogue memory lifecycle."""
import json
from pathlib import Path
import re
from secrets import token_hex

from harness.contracts import Usage
from harness.dialogue_context import CONTEXT_KIND, CONTEXT_MARKER
from harness.runtime.messages import ToolCallPart
from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.runtime.models.base import build_step

from .product import is_verified, record_task
from .session import product_session

_CAPTURE = re.compile(r"请记住：以后处理(?P<topic>[\u3400-\u9fff]{2,16})时，我偏好用标签 (?P<label>TAG-[a-f0-9]{10})。")
_QUERY = re.compile(r"处理(?P<topic>[\u3400-\u9fff]{2,16})时，我平时用什么标签？")
_PREFERENCE = re.compile(r"(?P<topic>[\u3400-\u9fff]{2,16})的固定标签为 (?P<label>TAG-[a-f0-9]{10})。")
_MISSING = "没有可用的已保存标签。"
_PHASES = ("before", "capture", "recalled", "revised", "forgotten")


def _frame(messages):
    frames = [json.loads(message["content"].removeprefix(CONTEXT_MARKER)) for message in messages
              if message.get("kind") == CONTEXT_KIND and message.get("role") == "user"
              and message["content"].startswith(CONTEXT_MARKER)]
    value, = frames
    return value


def _label(text, pattern, topic):
    match = pattern.fullmatch(text)
    return match["label"] if match and match["topic"] == topic else None


def _step(context):
    """Only parse the current goal and the runtime's authorized preference block."""
    goal = context.goal
    if capture := _CAPTURE.fullmatch(goal):
        summary = f"{capture['topic']}的固定标签为 {capture['label']}。"
        return build_step(model="scripted", protocol="scripted", text="", usage=Usage(), calls=[
            ToolCallPart(id="memory-submit", name="submit_result", args={
                "summary": "已提出一条记忆，等待确认。",
                "personal_preference": {"summary": summary, "evidence": [{"origin": "current", "text": goal}]},
            }),
        ])
    question = _QUERY.fullmatch(goal)
    if question:
        preferences = _frame(context.messages)["preferences"]
        labels = {_label(p["text"], _PREFERENCE, question["topic"]) for p in preferences
                  if not p.get("requires_original")}
        labels.discard(None)
        if len(labels) == 1:
            return result_step(f"你保存的标签是 {labels.pop()}。")
    return result_step(_MISSING)


async def exercise(root: Path) -> dict:
    return await _exercise(root, "资料归档")


async def _exercise(root: Path, topic: str) -> dict:
    if not re.fullmatch(r"[\u3400-\u9fff]{2,16}", topic):
        raise ValueError("expected a short synthetic topic")
    initial, updated = (f"TAG-{token_hex(5)}" for _ in range(2))
    while updated == initial:
        updated = f"TAG-{token_hex(5)}"
    question = f"处理{topic}时，我平时用什么标签？"
    capture = f"请记住：以后处理{topic}时，我偏好用标签 {initial}。"
    revision = f"{topic}的固定标签为 {updated}。"
    model = ScriptedModelAdapter([_step] * len(_PHASES), max_output_tokens=1024)
    records = {}
    turns = {}
    async with product_session(root, model) as (system, api, routes):
        async def request(method, path, **kwargs):
            return (await api.request(method, path, **kwargs)).raise_for_status().json()

        async def ask(phase, text):
            cid = (await request("POST", "/conversations", json={"title": f"合成记忆检查 {phase}"}))["id"]
            receipt = await request("POST", f"/conversations/{cid}/messages",
                                    headers={"Idempotency-Key": phase}, json={"text": text})
            start = len(model.calls)
            report = await system.worker().run_once()
            if report is None or report.task_id != receipt["task_id"]:
                raise LookupError("normal Worker did not pick up the submitted task")
            visible = await request("GET", f"/conversations/{cid}/messages")
            turns[phase] = {
                "conversation_id": cid, "submitted": text, "receipt": receipt, "timeline": visible["items"],
                "model_inputs": [{"goal": call.goal, "task_id": call.task_id, "messages": call.messages,
                                  "memory_refs": call.memory_refs} for call in model.calls[start:]],
                "task": await record_task(api, system, report),
            }

        await request("PATCH", "/me", json={"use_memory": True})
        await ask("before", question)
        await ask("capture", capture)
        listing = await request("GET", "/me/memory?include_text=true")
        proposed, = listing["candidates"]
        records["candidate"] = await request("GET", f"/memories/{proposed['id']}")
        confirmed = await request("POST", f"/memories/{proposed['id']}/confirm")
        records["confirmed"] = await request("GET", f"/memories/{confirmed['id']}")
        await ask("recalled", question)
        revised = await request("POST", f"/memories/{confirmed['id']}/revise",
                                json={"text": revision, "summary": revision, "tags": confirmed["tags"]})
        records["revised"] = await request("GET", f"/memories/{revised['id']}")
        await ask("revised", question)
        records["forgotten"] = await request("POST", f"/memories/{revised['id']}/forget")
        records["remaining"] = (await request("GET", "/me/memory?include_text=true"))["confirmed"]
        await ask("forgotten", question)

    return {"topic": topic, "turns": turns, "records": records, "product_routes": routes,
            "adapter_calls": len(model.calls), "tool_actions": sum(turn["task"]["usage"]["tool_calls"] for turn in turns.values())}


def check(state: dict) -> bool:
    """Independently check the serialized receipts, exact input and delivered text."""
    try:
        return _check(state)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return False


def _check(state):
    topic, turns, records = state["topic"], state["turns"], state["records"]
    if set(turns) != set(_PHASES) or len({t["conversation_id"] for t in turns.values()}) != len(_PHASES):
        return False
    routes = state["product_routes"]
    if (not isinstance(routes, list) or routes.count("POST /conversations/{cid}/messages") != len(_PHASES)
            or not {"GET /me/memory", "POST /memories/{memory_id}/confirm", "POST /memories/{memory_id}/revise",
                    "POST /memories/{memory_id}/forget"} <= set(routes)):
        return False
    initial = _label(turns["capture"]["submitted"], _CAPTURE, topic)
    confirmed, revised = records["confirmed"], records["revised"]
    updated = _label(revised["text"], _PREFERENCE, topic)
    if not initial or not updated or updated == initial or initial != _label(confirmed["text"], _PREFERENCE, topic):
        return False
    candidate = records["candidate"]
    c, m, n, f = candidate["record"], confirmed["record"], revised["record"], records["forgotten"]
    observation = {"origin": "current", "text": turns["capture"]["submitted"],
                   "source_ref": f"task:{turns['capture']['receipt']['task_id']}:proposal:0"}
    if (len({c["id"], m["id"], n["id"]}) != 3 or c["observations"] != [observation]
            or c["status"] != "candidate" or candidate["text"] != confirmed["text"]
            or m["status"] != "confirmed" or n["status"] != "confirmed"
            or not c["version"] < m["version"] < n["version"]
            or f["id"] != n["id"] or f["end_reason"] != "retracted" or not f["ended_at"] or records["remaining"] != []):
        return False

    expected = {"recalled": (m, initial), "revised": (n, updated)}
    for phase in _PHASES:
        turn = turns[phase]
        task, receipt = turn["task"], turn["receipt"]
        if task["status"] != "succeeded" or not task["result_ref"] or not is_verified(task):
            return False
        if task["id"] != receipt["task_id"] or task["usage"]["model_calls"] != 1:
            return False
        if not _verified_turn(turn, topic, expected.get(phase), phase == "capture", (initial, updated)):
            return False
    return (len({turn["receipt"]["task_id"] for turn in turns.values()}) == len(_PHASES)
            and type(state["adapter_calls"]) is int and state["adapter_calls"] == len(_PHASES)
            and type(state["tool_actions"]) is int
            and state["tool_actions"] == sum(t["task"]["usage"]["tool_calls"] for t in turns.values()) == 0)


def _verified_turn(turn, topic, expected, capture, values):
    message, reply = turn["timeline"]
    model, = turn["model_inputs"]
    task, receipt = turn["task"], turn["receipt"]
    question = turn["submitted"]
    if ((not capture and not _QUERY.fullmatch(question)) or (not capture and _QUERY.fullmatch(question)["topic"] != topic)
            or model["goal"] != question or model["task_id"] != task["id"]
            or message["id"] != receipt["message_id"] or message["text"] != question or message["kind"] != "user"
            or reply["kind"] != "assistant" or reply["status"] != "succeeded" or reply["id"] != receipt["reply_id"]
            or reply["task_id"] != task["id"]):
        return False
    frame = _frame(model["messages"])
    if any(frame[key] for key in ("history_summary", "history_candidates", "recent_turns", "references")):
        return False
    if capture:
        return (not frame["preferences"] and not model["memory_refs"]
                and reply["text"] == "已提出一条记忆，等待确认。")
    if any(value in str(row) for row in model["messages"] if row.get("kind") != CONTEXT_KIND for value in values):
        return False
    if not expected:
        return not frame["preferences"] and not model["memory_refs"] and reply["text"] == _MISSING
    preference, = frame["preferences"]
    record, value = expected
    ref = f"memory:{record['id']}@{record['version']}"
    return (preference["ref"] == ref and model["memory_refs"] == [ref]
            and _label(preference["text"], _PREFERENCE, topic) == value
            and reply["text"] == f"你保存的标签是 {value}。")
