"""Prompt-time proposals backed by bounded, owner-authored dialogue observations."""
import logging
import re

from sqlalchemy.exc import SQLAlchemyError

from ..contracts import Actor, HarnessError, MemoryKind, MemoryObservation, NotFound, TaskStatus
from ..dialogue_presentation import redact_text
from .recommendations import enduring_preference, no_memory

log = logging.getLogger(__name__)
_DURABLE = re.compile(
    r"(?:以后|今后|往后|从现在起|长期|每次|默认(?:用|采用|保持)|我(?:通常|一般|一直)?(?:更)?"
    r"(?:偏好|喜欢|习惯|倾向于)|(?:我的)?(?:固定|日常)(?:格式|习惯)|"
    r"\b(?:from now on|in future|I (?:always |usually )?prefer|my (?:preference|default)|please always)\b)",
    re.IGNORECASE,
)
_SENSITIVE = re.compile(
    r"(?:https?://|@|[\x00-\x08\x0b\x0c\x0e-\x1f]|密码|密钥|令牌|身份证|护照|银行卡|病历|"
    r"地址|住址|电话号码|手机号|\b(?:password|credential|api[_ -]?key|access[_ -]?token|"
    r"social security|private key)\b)",
    re.IGNORECASE,
)
MEMORY_REFUSAL = "本轮未允许使用个人记忆。"
DIALOGUE_CAPABILITIES = {"dialogue_text@1", "dialogue_text@2"}
_HISTORY_TURNS = 8
_MODEL_FIELD = {
    "type": "object",
    "description": (
        "Optional, private proposal for the user to review. Write a concise standalone summary in the user's language. "
        "Cite one exact user excerpt from the current turn when the user explicitly states a durable preference. "
        "For an implicit preference, require two independently repeated requests for the same style, approach, or format: "
        "one exact excerpt from this turn and one exact excerpt from an earlier user turn in recent_turns. "
        "Never quote the assistant, files, other people, or inferred history notes. Omit the proposal when requests are "
        "unrelated, one-off, uncertain, sensitive, or describe secrets."
    ),
    "properties": {
        "summary": {"type": "string", "minLength": 4, "maxLength": 280,
                    "description": "Generalize the preference in your own words. Do not copy the evidence."},
        "evidence": {"type": "array", "minItems": 1, "maxItems": 2, "items": {
            "type": "object",
            "properties": {"origin": {"type": "string", "enum": ["current", "earlier"]},
                           "text": {"type": "string", "minLength": 4, "maxLength": 180}},
            "required": ["origin", "text"],
        }},
    },
    "required": ["summary", "evidence"],
}


def _safe(text):
    return bool(len(text.strip()) >= 4 and not _SENSITIVE.search(text) and redact_text(text) == text)


def _owns_turn(actor, task):
    return (task.scope_id == actor.scope_id and task.actor_id == actor.actor_id
            and task.capability_ref in DIALOGUE_CAPABILITIES and task.request_key.startswith("dialogue:"))


_DECLINES_STORAGE = re.compile(
    r"不要记(?:下|住|录)|别记(?:下|住|录)|不(?:要|用)保存|不要存入|"
    r"\b(?:do not|don['’]t|never)\s+(?:save|store|remember|record)\b", re.I,
)


def _may_learn(text):
    return not (no_memory(text) or _DECLINES_STORAGE.search(text)) and enduring_preference(text)


def _advice_correction(body):
    # A reply may correct a recommendation. Only the user's own, standalone
    # instruction can provide evidence, never the quoted assistant message.
    text = body.get("text", "").strip()
    if (not _safe(text) or len(text) > 120 or re.search(r"今天|这次|暂时|本次|刚才|不要记|别记|不用记|[？?]", text)
            or not _may_learn(text)):
        return None
    if re.match(r"^(?:(?:以后|今后|往后|从现在起).{0,50}?我(?:更)?(?:偏好|倾向于)|"
                r"(?:from now on|in (?:the )?future)[,\s]+I (?:would )?prefer\b)", text, re.I):
        return "advice.context"
    if not re.match(r"^(?:我(?:没|没有)车[，,])?(?:请)?(?:以后|今后|往后|少推|多推|少科普|选书时|从现在起|别再|不要推荐|不用推荐)", text):
        return None
    if re.search(r"洗车|打球|篮球|户外运动|天气建议|活动建议", text):
        return "advice.weather"
    if re.search(r"书籍|选书|书单|科普|工程实践|推荐书", text):
        return "advice.books"
    if re.search(r"优先|不再推荐|别(?:再)?(?:给我)?推|不(?:要|用)?(?:给我)?推荐|只推荐|建议时|先考虑|避免推荐|少推|多推", text):
        return "advice.context"
    return None


def _entry_is_plain(entry, conversation, independent):
    body = entry["body"]
    excluded = ("sources", "notices", "attachments")
    if independent:
        excluded += ("images",)
        if not _advice_correction(body):
            excluded += ("reply_to",)
    else:
        excluded += ("personal_refs", "memory_evidence")
    return (entry["position"] > conversation["cleared"] and conversation["kind"] in {"ordinary", "dara"}
            and entry["kind"] == "turn" and body["mode"] == "text" and not any(body.get(key) for key in excluded))


async def _plain_turn(dialogue, actor, task, *, independent):
    if not _owns_turn(actor, task):
        return None
    entry = await dialogue.store.run_entry(task.id)
    if not entry or entry["task_id"] != task.id:
        return None
    try:
        conversation = await dialogue.store.get("conversations", entry["conversation_id"], actor)
    except NotFound:
        return None
    return (entry, conversation) if _entry_is_plain(entry, conversation, independent) else None


async def plain_personal_turn(dialogue, actor, task, *, independent=False):
    return bool(await _plain_turn(dialogue, actor, task, independent=independent))


async def eligible_turn(dialogue, task):
    if not _safe(task.goal) or no_memory(task.goal) or _DECLINES_STORAGE.search(task.goal):
        return False
    actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
    return ((await dialogue.store.profile(actor))["use_memory"] and
            await plain_personal_turn(dialogue, actor, task, independent=True))


def submission_for_preference(spec):
    return spec.model_copy(update={
        "description": spec.description + " When appropriate, return the optional personal_preference separately.",
        "input_schema": spec.input_schema | {
            "properties": spec.input_schema["properties"] | {"personal_preference": _MODEL_FIELD},
        },
    })


def dialogue_preference_source(task):
    return f"task:{task.id}:proposal:0"


async def _previous_observation(dialogue, actor, conversation, entry, text):
    _, rows = await dialogue.store.page(actor, conversation["id"], before=entry["position"], limit=_HISTORY_TURNS)
    for row in rows[:_HISTORY_TURNS]:
        if not _entry_is_plain(row, conversation, independent=True) or text not in row["body"]["text"]:
            continue
        prior = await dialogue.tasks.get(actor.scope_id, row["task_id"])
        if _owns_turn(actor, prior) and prior.status is TaskStatus.SUCCEEDED and _safe(prior.goal) and _may_learn(prior.goal):
            return MemoryObservation(origin="earlier", text=text, source_ref=dialogue_preference_source(prior))
    return None


async def _observations(dialogue, task, draft):
    summary = draft.summary.strip()
    snippets = {item.origin: item.text.strip() for item in draft.evidence}
    current = snippets.get("current", "")
    if (len(snippets) != len(draft.evidence) or not _safe(summary)
            or not all(_safe(text) for text in snippets.values()) or current not in task.goal
            or not current or any(summary.rstrip("。.!！？?") == text.rstrip("。.!！？?") for text in snippets.values())):
        return None
    actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
    if not _safe(task.goal) or not (await dialogue.store.profile(actor))["use_memory"]:
        return None
    turn = await _plain_turn(dialogue, actor, task, independent=True)
    if not turn:
        return None
    observations = [MemoryObservation(origin="current", text=current, source_ref=dialogue_preference_source(task))]
    if "earlier" in snippets:
        entry, conversation = turn
        earlier = await _previous_observation(dialogue, actor, conversation, entry, snippets["earlier"])
        if not earlier:
            return None
        observations.append(earlier)
    elif not _DURABLE.search(current) and not _advice_correction({"text": current}):
        return None
    return observations


async def observations_available(dialogue, record, actor=None):
    from ..delivery.service import source_task_id

    for observation in record.observations:
        try:
            task = await dialogue.tasks.get(record.scope_id, source_task_id(observation.source_ref))
        except NotFound:
            return False
        actor = actor or Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        if (observation.source_ref != dialogue_preference_source(task)
                or not await plain_personal_turn(dialogue, actor, task, independent=True)):
            return False
    return True


async def propose_after_dialogue(dialogue, task, outcome):
    draft = outcome.personal_preference
    if task.status != TaskStatus.SUCCEEDED or not _may_learn(task.goal):
        return
    try:
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        topic = _advice_correction({"text": task.goal})
        if topic and (await dialogue.store.profile(actor))["use_memory"]:
            turn = await _plain_turn(dialogue, actor, task, independent=True)
            if turn and turn[0]["body"]["text"].strip() == task.goal.strip():
                preference = task.goal.strip()
                if topic == "advice.weather":
                    preference = re.sub(r"^我(?:没|没有)车[，,]|[，,。]我(?:没|没有)车[。！!]?$", "", preference)
                evidence = MemoryObservation(origin="current", text=preference,
                                             source_ref=dialogue_preference_source(task))
                await dialogue.delivery.memory.propose(
                    task.scope_id, MemoryKind.PREFERENCE, preference, summary=preference,
                    observations=[evidence], tags=[f"actor:{task.actor_id}", topic],
                    source_ref=evidence.source_ref, actor_id=task.actor_id)
                return
        if draft is None or re.search(r"^(?:今天|这次|本次|暂时).{0,12}(?:别|不)", task.goal):
            return
        observations = await _observations(dialogue, task, draft)
        if not observations:
            return
        summary = draft.summary.strip()
        await dialogue.delivery.memory.propose(
            task.scope_id, MemoryKind.PREFERENCE, summary, summary=summary, observations=observations,
            tags=[f"actor:{task.actor_id}"], source_ref=dialogue_preference_source(task), actor_id=task.actor_id,
        )
    except (HarnessError, OSError, SQLAlchemyError, ValueError) as exc:
        log.warning("dialogue preference candidate could not be stored (%s)", type(exc).__name__)
