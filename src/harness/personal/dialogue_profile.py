"""Actor-owned preferences and watches used by the dialogue product."""
from collections import OrderedDict
from datetime import timedelta
import re

from ..contracts import MemoryKind, MemoryStatus, NotFound
from ..dialogue_context import _terms
from ..storage.memory_store import is_current
from ..storage.runtime_controls import pause_keys
from .dialogue_memory import observations_available, plain_personal_turn
from .memory_lookup import memory_coordinates
from .recommendations import _NO_MEMORY, advice_allowed, advice_rank, advice_topic, context_overlap

DISPLAY_VALUES = {
    "display.language": {"zh", "en"},
    "display.detail": {"brief", "standard", "detailed"},
    "display.presentation": {"chart", "table", "chart_and_table"},
}
_EXACT_DIALOGUE_VALUES = (
    (r"(?:以后|今后)?(?:请)?用(?:简体)?中文回答|(?:please )?(?:respond|reply) in (?:simplified )?chinese",
     "language", "zh"),
    (r"(?:以后|今后)?(?:请)?用英文回答|(?:please )?(?:respond|reply) in english",
     "language", "en"),
    (r"(?:以后|今后)?(?:请)?(?:简短|精简|简洁)(?:地)?回答|(?:i prefer |please keep )(?:concise|brief) (?:answers|replies)",
     "detail", "brief"),
    (r"(?:以后|今后)?(?:请)?详细回答|i prefer detailed (?:answers|replies)", "detail", "detailed"),
)
_RULE_VALUES = {
    "coral": ("color", "珊瑚色", "coral"),
    "blue": ("color", "蓝色", "blue"),
    "red": ("color", "红色", "red"),
    "green": ("color", "绿色", "green"),
    "orange": ("color", "橙色", "orange"),
    "gray": ("color", "灰色", "gray", "grey"),
    "purple": ("color", "紫色", "purple"),
    "yellow": ("color", "黄色", "yellow"),
    "black": ("color", "黑色", "black"),
    "white": ("color", "白色", "white"),
    "table": ("format", "表格", "tables", "a table"),
    "bullets": ("format", "项目符号", "要点列表", "bullet points"),
    "citations": ("format", "引用", "引文", "citations"),
    "code_block": ("format", "代码块", "code blocks"),
    "chart": ("format", "图表", "charts"),
}
_RULE_OBJECTS = {alias: (definition[0], value) for value, definition in _RULE_VALUES.items()
                 for alias in definition[1:]}
_RULE_CONDITIONS = {
    "报告中": "in_reports", "在报告中": "in_reports", "in reports": "in_reports",
    "工作日": "weekdays", "在工作日": "weekdays", "on weekdays": "weekdays",
    "周末": "weekends", "在周末": "weekends", "on weekends": "weekends",
}
_RULE = re.compile(
    r"(?:(?:最终约束|固定要求|硬性要求)(?:是|为|[：:])|(?:the final constraint is )\s*)?"
    r"(?:(?P<condition>报告中|在报告中|工作日|在工作日|周末|在周末|in reports|on weekdays|on weekends)[，,]?\s*)?"
    r"(?:(?:以后|今后)?请?|please )"
    r"(?:(?P<avoid>不要使用|不使用|不要用|勿用|避免使用|不用|do not use|avoid)\s*|"
    r"(?:使用|用|采用|use)\s*)"
    r"(?P<object>.+?)(?:回答)?",
    re.I,
)
_UNRESOLVED_CONDITION = re.compile(
    r"更正|修订|改为|改成|但是|不过|但仅|但只|仅限|仅在|只限|只在|除非|除外|例外|唯有|才可|"
    r"截止|截至|直到|至少在|本周|下周|本月|下月|月底|临时|暂时|生效|失效|"
    r"\b(?:correction|instead|except|unless|only|until|before|after|once|starting|temporar\w*)\b",
    re.I,
)
_RULE_OBJECT_IN_PROSE = re.compile("|".join(
    re.escape(alias) if not alias.isascii() else r"\b" + re.escape(alias) + r"\b"
    for alias in _RULE_OBJECTS
), re.I)


def _preference_rules(text):
    clauses = [part.strip().rstrip("。！？.!?；;") for part in _SENTENCES.split(text) if part.strip()]
    rules = []
    for clause in clauses:
        match = _RULE.fullmatch(clause.casefold())
        if not match or match["object"] not in _RULE_OBJECTS:
            # A later correction or caveat may qualify an earlier standalone
            # rule. Preserve the complete user data and publish no fragment as
            # an unconditional system preference when we cannot interpret it.
            if (_UNRESOLVED_CONDITION.search(clause)
                    or (_RULE_OBJECT_IN_PROSE.search(clause) and _LIMITING_CLAUSE.search(clause))):
                return []
            continue
        action, value = _RULE_OBJECTS[match["object"]]
        rule = {"action": action, "value": value, "polarity": "avoid" if match["avoid"] else "use"}
        if match["condition"]:
            rule["condition"] = _RULE_CONDITIONS[match["condition"]]
        if rule not in rules:
            rules.append(rule)
    conflict = {(rule["action"], rule["value"]) for rule in rules for other in rules
                if (rule["action"], rule["value"]) == (other["action"], other["value"])
                and rule["polarity"] != other["polarity"]}
    return [rule for rule in rules if (rule["action"], rule["value"]) not in conflict][:4]


def preference_semantics(record, text):
    tags = [tag for tag in record.tags if tag.startswith("display.")]
    value = text.strip()
    if tags:
        if len(tags) == 1 and value in DISPLAY_VALUES.get(tags[0], ()):
            return {"scope": "reports_only", "dimension": tags[0].split(".")[1], "value": value}
        return None
    value = value.rstrip("。.!！").casefold()
    for pattern, dimension, selected in _EXACT_DIALOGUE_VALUES:
        if re.fullmatch(pattern, value):
            return {"scope": "conversation", "dimension": dimension, "value": selected}
    rules = _preference_rules(value)
    return {"scope": "conversation", "requires_data": True, **({"rules": rules} if rules else {})}


def personal_preference(record, actor, now):
    return (record.scope_id == actor.scope_id and record.source_ref == f"user:{actor.actor_id}"
            and record.kind == MemoryKind.PREFERENCE and record.status == MemoryStatus.CONFIRMED
            and record.subject_ref is None and is_current(record, now))


async def authorized_preference(dialogue, record, actor):
    from ..delivery.service import source_task_id

    if not personal_preference(record, actor, dialogue.clock()):
        return False
    if record.observations:
        return await observations_available(dialogue, record, actor)
    try:
        artifact = await dialogue.repos.artifacts.get(actor.scope_id, record.content_ref)
        if artifact.source_refs == [f"user:{actor.actor_id}"]:
            return True
        if len(artifact.source_refs) != 1 or not artifact.source_refs[0].startswith("task:"):
            return False
        task = await dialogue.tasks.get(actor.scope_id, source_task_id(artifact.source_refs[0]))
        return await plain_personal_turn(dialogue, actor, task)
    except NotFound:
        return False


_LIMITING_CLAUSE = re.compile(
    r"不要|不应|不能|不允许|避免|除非|除了|禁止|仅|只|必须|需要|不得|没有|无须|无需|绝不|"
    r"如果|若|当.{1,20}时|直到|截至|之前|之后|暂时|本周|下周|每日|每次|工作日|节假日|"
    r"\d{1,4}\s*(?:年|月|日|小时|天|周|次|点|[:：])|"
    r"\b(?:not|never|no|avoid|except|unless|only|must|required|without|if|when|until|before|after|"
    r"for \d+|temporarily|weekly|weekdays?|daily|always)\b",
    re.I,
)
_SENTENCES = re.compile(r"(?<=[。？！；!?;])\s*|(?<=\.)\s+|\n+")


def _compact_preference(text, limit):
    if len(text) <= limit:
        return text, False
    clauses = [part.strip() for part in _SENTENCES.split(text) if part.strip()]
    # Preserve limiting clauses verbatim, including repetitions when they carry
    # a different adjacent condition. Only duplicate ordinary clauses collapse.
    mandatory = {i for i, part in enumerate(clauses) if _LIMITING_CLAUSE.search(part)}
    mandatory |= {i - 1 for i in mandatory if i > 0}
    keep = set(mandatory)
    seen = {clauses[i] for i in keep}
    if len("\n".join(clauses[i] for i in sorted(keep))) > limit:
        return "", True
    for i, part in enumerate(clauses):
        if i in keep or part in seen:
            continue
        candidate = "\n".join(clauses[j] for j in sorted(keep | {i}))
        if len(candidate) > limit:
            return "", True
        seen.add(part)
        keep.add(i)
    return "\n".join(clauses[i] for i in sorted(keep)), False


async def current_preference(dialogue, actor, ref):
    memory_id, version = memory_coordinates(ref)
    if not (await dialogue.store.profile(actor))["use_memory"]:
        raise NotFound("memory not found")
    record = await dialogue.repos.memories.get(actor.scope_id, memory_id)
    if record.version != version or not await authorized_preference(dialogue, record, actor):
        raise NotFound("memory not found")
    return record


class PreferenceCompactor:
    """Process-local memo of derived excerpts. Authorization still uses live records."""

    def __init__(self):
        self.entries = OrderedDict()

    def prune(self, actor, active=()):
        for key in tuple(self.entries):
            scope_id, actor_id, memory_id, version, content_ref, _ = key
            if ((scope_id, actor_id) == (actor.scope_id, actor.actor_id)
                    and (memory_id, version, content_ref) not in active):
                self.entries.pop(key, None)

    async def get(self, dialogue, actor, record, limit):
        key = (actor.scope_id, actor.actor_id, record.id, record.version, record.content_ref, limit)
        try:
            result = self.entries[key]
        except KeyError:
            current, text = await dialogue.delivery.memory.read(actor.scope_id, actor.actor_id, record.id)
            if current.version != record.version or current.content_ref != record.content_ref:
                raise NotFound("memory not found")
            compact, requires_original = _compact_preference(text, limit)
            result = {"ref": f"memory:{record.id}@{record.version}", "text": compact,
                      "truncated": len(text) > limit, "requires_original": requires_original,
                      "semantics": preference_semantics(record, text)}
        await current_preference(dialogue, actor, result["ref"])
        self.entries[key] = result
        self.entries.move_to_end(key)
        if len(self.entries) > 64:
            self.entries.popitem(last=False)
        return result


_PREFERENCE_CANDIDATES = 40
_RECENT_PREFERENCES = 12
_PIN_FRESHNESS = timedelta(days=30)
_ADVICE_ORDER = 60
_ENGLISH_MEMORY_OPT_OUT = re.compile(
    r"\b(?:do not|don['’]t|never)\s+(?:use|read|consult|refer to)\s+"
    r"(?:(?:my|any|saved|personal)\s+){0,3}(?:memories|memory|preferences)\b", re.I,
)


def memory_opt_out(goal):
    return bool(_NO_MEMORY.search(goal) or _ENGLISH_MEMORY_OPT_OUT.search(goal))


def _topic_matches(record, query):
    tags = tuple(tag.casefold() for tag in record.tags if tag.casefold() != "pinned")
    summary = record.summary.strip().casefold()
    matches = query & _terms(" ".join((summary, *tags)))
    if len(matches) != 1:
        return len(matches)
    term = next(iter(matches))
    if not "\u3400" <= term[0] <= "\u9fff":
        return 1
    # A lone Chinese bigram inside a description often names a shared format,
    # not a shared topic. A leading topic or an explicit tag still allows short names.
    return int(summary.startswith(term) or term in tags)


def _preference_rank(record, query, now):
    matches = _topic_matches(record, query)
    pinned = "pinned" in record.tags
    # Relevance comes first. A pin breaks ties within a freshness band, so
    # equal topical evidence from a recent correction outranks an old pin.
    return (matches, record.updated_at > now - _PIN_FRESHNESS, bool(matches and pinned), record.updated_at, record.id)


async def prompt_preferences(dialogue, actor, goal, *, project=False):
    profile = await dialogue.store.profile(actor)
    if not profile["use_memory"] or memory_opt_out(goal):
        dialogue.preference_compactor.prune(actor)
        return {}
    service = dialogue.delivery.memory
    now = dialogue.clock()
    records = await service.memories.list(actor.scope_id, now=now, kinds=[MemoryKind.PREFERENCE],
                                         statuses=[MemoryStatus.CONFIRMED], source_ref=f"user:{actor.actor_id}",
                                         limit=_PREFERENCE_CANDIDATES)
    query = _terms(goal)
    topic = None if project else advice_topic(goal)
    display, topical, global_rules, fallback = [], [], [], []
    for index, record in enumerate(records):
        report = any(tag.startswith("display.") for tag in record.tags)
        if (report and (project or index >= _RECENT_PREFERENCES)) or not await authorized_preference(dialogue, record, actor):
            continue
        if report:
            display.append(record)
            continue
        if "advice.context" in record.tags and not project and advice_allowed(goal):
            overlap = context_overlap(record.summary, goal)
            priority = 60 + overlap if overlap and "weather.city" not in record.tags else None
        else:
            priority = advice_rank(record, topic)
        if priority is None:
            continue
        rank = _preference_rank(record, query, now)
        if priority:
            # A topical, confirmed correction is ordered by freshness before
            # wording overlap. Different rules remain visible for comparison.
            rank = (_ADVICE_ORDER, True, False, record.updated_at, record.id)
        if rank[0]:
            topical.append((rank, record))
        elif index < _RECENT_PREFERENCES and not project:
            # Past global language/detail rules still apply regardless of
            # topic. A topical pin with no overlap stays out.
            try:
                compact = await dialogue.preference_compactor.get(dialogue, actor, record, 600)
            except NotFound:
                continue
            if "dimension" in compact["semantics"]:
                global_rules.append((rank, record))
            elif "pinned" not in record.tags:
                fallback.append((rank, record))

    result = {}
    remaining = 1600
    active = set()
    report_dimensions = set()
    for record in display:
        if len(report_dimensions) >= len(DISPLAY_VALUES):
            break
        try:
            compact = await dialogue.preference_compactor.get(dialogue, actor, record, 100)
        except NotFound:
            continue
        semantics = compact["semantics"]
        if not semantics or semantics["dimension"] in report_dimensions:
            continue
        report_dimensions.add(semantics["dimension"])
        result[record.id] = compact
        active.add((record.id, record.version, record.content_ref))
    if (topic or any(rank[0] >= _ADVICE_ORDER for rank, _ in topical)) and global_rules:
        topical = sorted(topical, key=lambda row: row[0], reverse=True)[:3]
    ordinary = [*(topical or ([] if topic or not advice_allowed(goal) else fallback)), *global_rules]
    for rank, record in sorted(ordinary, key=lambda item: item[0], reverse=True):
        if len(result) - len(report_dimensions) >= 4 or remaining < 100:
            break
        try:
            compact = await dialogue.preference_compactor.get(dialogue, actor, record, min(600, remaining))
        except NotFound:
            continue
        if rank[0] >= _ADVICE_ORDER:
            compact = compact | {"record_updated_at": record.updated_at.isoformat()}
        result[record.id] = compact
        active.add((record.id, record.version, record.content_ref))
        remaining -= len(compact["text"])
    dialogue.preference_compactor.prune(actor, active)
    return result


async def current_fact(dialogue, actor, ref):
    memory_id, version = memory_coordinates(ref)
    if not (await dialogue.store.profile(actor))["use_memory"]:
        raise NotFound("memory not found")
    record = await dialogue.repos.memories.get(actor.scope_id, memory_id)
    if (record.version != version or record.source_ref != f"user:{actor.actor_id}" or record.subject_ref is not None
            or record.kind != MemoryKind.FACT or record.status != MemoryStatus.CONFIRMED
            or not is_current(record, dialogue.clock())):
        raise NotFound("memory not found")
    await dialogue.memory_owner(actor, record)
    if not await dialogue.delivery.memory_permitted(record, actor=actor):
        raise NotFound("memory not found")
    return record


async def watches(system, actor, metric="", *, project_id=None):
    needle = metric.strip().casefold()
    pauses = await system.repos.events.pauses()
    output = []
    for sub in await system.repos.subscriptions.list_for_scope(actor.scope_id):
        if sub.owner_id != actor.actor_id or sub.capability_ref != "analysis_watch@1" or sub.status != "active":
            continue
        if sub.expires_at is not None and sub.expires_at <= system.clock():
            continue
        watch = sub.watch or {}
        label = watch.get("column", "")
        if needle and all(needle != part.strip().casefold() for part in (label, sub.goal, *sub.focus)):
            continue
        try:
            await system.dialogue.subscription_access(sub, actor)
            origin = await system.dialogue.subscription_conversation(actor, sub)
            project = (await system.dialogue.store.get("projects", origin["project_id"], actor)
                       if origin and origin["project_id"] else None)
        except NotFound:
            continue
        if project_id and (project is None or project["id"] != project_id):
            continue
        output.append({"id": sub.id, "metric": label, "goal": sub.goal, "query_index": watch.get("query_index"),
                       "project_id": project["id"] if project else None, "project_name": project["name"] if project else None,
                       "quiet_hours": sub.quiet_hours, "delivery_mode": sub.delivery_mode,
                       "schedule": sub.schedule, "version": sub.version, "paused": bool(pauses.intersection(
                           pause_keys(actor.scope_id, sub.id, actor_id=actor.actor_id)))})
    return sorted(output, key=lambda row: (row["metric"], row["project_name"] or "", row["id"]))
