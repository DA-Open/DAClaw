"""Explicitly enabled manual preferences for the actor's scheduled paper task."""

from dataclasses import dataclass
from hashlib import sha256
import re

from ..contracts import MemoryKind, MemoryStatus, NotFound, canonical_json
from .dialogue_profile import personal_preference


_THIRD_PARTY = re.compile(
    r"(?:帮|替|给|为)(?:我的|我家|我(?=同事|朋友|家人|伴侣|孩子)|同事|朋友|家人|他人|别人|对方|第[三3]方|"
    r"[他她][们]?(?=[做选查搜找推荐挑筛]))|(?:给|替|帮|为)(?!我|自己|本人|本账号)[^。；\n]{1,16}(?:选|查|搜|找|推荐|挑|筛)|"
    r"我(?:的)?(?:同事|朋友|家人|伴侣|孩子)|\b(?i:on behalf of|(?:for (?:my |our |the )?|my |our )"
    r"(?:colleague|friend|partner|client|student|manager|other person))\b|\bfor [A-Z][a-z]+\b"
)
_PAPER = re.compile(r"论文|文献|研究文章|\b(?:papers?|articles?|preprints?)\b", re.I)
_RESEARCH = re.compile(r"研究方向|研究主题|研究领域|重点方向|学术|科研|评估方法|\b(?:research|arxiv|doi)\b", re.I)
_TEMPORARY = re.compile(r"本次|仅这次|这一次|临时|\b(?:this time|one[- ]time|for this run)\b", re.I)
_CONDITIONAL = re.compile(r"仅在|只在|除非|除外|工作日|周末|本周|下周|月底|\b(?:unless|except|only on|weekends?|weekdays?)\b", re.I)
_AVOID = re.compile(r"(?:不再关注|不关注|不喜欢|不偏好|不要(?:推荐|选|看)?|排除|避开|忽略|不想看|不看|不推荐|"
                    r"\b(?:(?:do not|don't) (?:recommend|select|include|prefer)|exclude|avoid|skip|no)\b)\s*", re.I)
_PREFER = re.compile(r"(?:研究方向(?:是|为|[：:])|关注|优先(?:关注|推荐|选择|选)?|偏好|喜欢|"
                     r"\b(?:research (?:focus|interest) (?:is|in)|prefer|focus on|prioriti[sz]e)\b)\s*", re.I)
_TERM = re.compile(r"[a-z][a-z0-9-]+(?:[ \t]+[a-z][a-z0-9-]+)*|[\u3400-\u9fff]{2,}", re.I)
_STOP = {"the", "and", "for", "are", "with", "about", "only", "paper", "papers", "articles", "research"}
_EXCLUSIVE = re.compile(r"只关注|仅关注|只推荐|仅推荐|只看|只选|仅选|\bonly (?:focus on|recommend|consider|select)\b", re.I)
_PAPER_TYPES = {"综述": ("survey", "systematic review", "literature review"),
                "survey": ("综述", "systematic review", "literature review"),
                "预印本": ("preprint", "pre-print"), "preprint": ("预印本", "pre-print")}


@dataclass(frozen=True)
class ManualPaperPreference:
    text: str
    revision: str


@dataclass(frozen=True)
class PaperPreferences:
    preferred: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()
    exclusive: tuple[str, ...] = ()
    revisions: tuple[str, ...] = ()

    @property
    def digest(self):
        if self.preferred or self.excluded or self.exclusive:
            return sha256(canonical_json([self.preferred, self.excluded, self.exclusive, self.revisions]).encode()).hexdigest()
        return ""


def _matches(pattern, clause):
    hit = pattern.search(clause)
    if not hit:
        return ()
    target = re.sub(r"^(?:关于|有关|涉及|包含|匹配|与|与之相关的|相关的|articles? (?:on|about)|papers? (?:on|about))\s*",
                    "", clause[hit.end():], flags=re.I)
    target = re.sub(r"(?:方向|领域|主题|方法|方面)?(?:相关)?(?:的)?(?:论文|文献|研究文章).*$", "", target)
    target = re.sub(r"\s+(?:papers?|articles?|preprints?)\b.*$", "", target, flags=re.I)
    target = re.sub(r"(?:相关|方向|领域|主题|研究|方面|方法|的)$", "", target.strip())
    concepts = re.split(r"、|\b(?:and|or)\b", target.casefold())
    return tuple(term for concept in concepts for term in _TERM.findall(concept)
                 if term not in _STOP and len(term) <= 40)[:5]


def personal_paper_task(instruction):
    return _THIRD_PARTY.search(instruction) is None


def paper_preferences(values, *, instruction, once):
    if not personal_paper_task(instruction):
        return PaperPreferences()
    # A one-run correction comes from the already confirmed schedule, not a memory mutation.
    local = _TEMPORARY.search(instruction)
    texts = [(instruction, "")] if local and once and not _CONDITIONAL.search(instruction) else []
    for value in values:
        text = value.text if isinstance(value, ManualPaperPreference) else value
        if (isinstance(text, str) and not _TEMPORARY.search(text) and not _CONDITIONAL.search(text)
                and not _THIRD_PARTY.search(text) and (_PAPER.search(text) or _RESEARCH.search(text))):
            texts.append((text, value.revision if isinstance(value, ManualPaperPreference) else ""))
    terms, exclusive, revisions = {}, (), []
    override = ()
    for text, revision in texts:
        local_terms = []
        used = False
        for clause in re.split(r"[。；;，,\n]|\bbut\b", text):
            avoid = bool(_AVOID.search(clause))
            focused = _EXCLUSIVE.search(clause)
            matched = _matches(_AVOID if avoid else _EXCLUSIVE if focused else _PREFER, clause)
            used = used or bool(matched)
            for term in matched:
                terms.setdefault(term, not avoid)
            if not avoid and matched:
                if focused and not exclusive and not override:
                    exclusive = matched
                local_terms.extend(matched)
        if local and once and text == instruction and local_terms:
            override = tuple(local_terms)
        if used and revision:
            revisions.append(revision)
    return PaperPreferences(override or tuple(term for term, keep in terms.items() if keep)[:12],
                            tuple(term for term, keep in terms.items() if not keep), exclusive, tuple(revisions))


def paper_matches(terms, text):
    folded = " ".join(text.casefold().split())

    def contains(term):
        if term.isascii():
            return bool(re.search(r"(?<![a-z0-9_-])" + re.escape(term) + r"(?![a-z0-9_-])", folded))
        return term in folded

    return tuple(term for term in terms if any(contains(v) for v in (term, *_PAPER_TYPES.get(term, ()))))


async def scheduled_preferences(dialogue, actor):
    if not (await dialogue.store.profile(actor))["use_memory"]:
        return []
    service = dialogue.delivery.memory
    records = await service.memories.list(actor.scope_id, now=dialogue.clock(), kinds=[MemoryKind.PREFERENCE],
                                         statuses=[MemoryStatus.CONFIRMED], source_ref=f"user:{actor.actor_id}", limit=12)
    approved = []
    for record in records:
        if any(tag.startswith("display.") or tag in {"advice.books", "advice.weather", "weather.city", "advice.context"}
               for tag in record.tags):
            continue
        try:
            current, content = await service.read(actor.scope_id, actor.actor_id, record.id)
            if current.version != record.version or current.observations or not personal_preference(current, actor, dialogue.clock()):
                continue
            artifact = await dialogue.repos.artifacts.get(actor.scope_id, current.content_ref)
            if artifact.source_refs != [f"user:{actor.actor_id}"]:
                continue
        except NotFound:
            continue
        # Incomplete negation or scope clauses must not become unconditional preferences.
        if len(content) > 300:
            continue
        approved.append(ManualPaperPreference(content, f"{current.id}@{current.version}"))
        if len(approved) == 4:
            break
    return approved
