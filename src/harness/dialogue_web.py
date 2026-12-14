"""Build a bounded public-query plan from the current question and same-chat public topic."""
from dataclasses import dataclass
from datetime import timedelta
import re
from zoneinfo import ZoneInfo

from .contracts import NotFound, TaskStatus
from .dialogue_presentation import redact_text

_FRESH = re.compile(r"今[日天早晚]|明[日天]|昨天|这周|本周|周末|本月|今年|最新|最近|近期|当前|现在|刚刚|盘[前中后]|早报|晚报|"
                    r"\b(?:today|tomorrow|yesterday|this week|this month|this weekend|latest|current(?:ly)?|recent|as of)\b", re.I)
_FACT = re.compile(r"股市|[AHＡＨ]股|港股|美股|大盘|开盘|收盘|指数|行情|公告|版本|发布|天气|预报|开馆|开放|营业|开门|"
                    r"闭馆|班次|时刻表|交通|展览|赛程|比赛结果|节假日|到站|停运|延误|服务状态|"
                    r"\b(?:stock market|market open|market close|opening hours?|weather|forecast|notice|release|version|"
                    r"schedule|timetable|service status|service alerts?|traffic|exhibitions?|score|results?)\b", re.I)
_DENY = re.compile(r"(?:不(?:要|必|用|许|能|再)?|勿|禁止|避免|别|无需|仅离线)(?:再|去|使用|用|尝试)?\s*"
                   r"(?:联网|上网|查网|上?网(?:络|上|页)?(?:搜索|查找|检索)?|在线查询|搜索|检索)|"
                   r"请离线|仅离线|离线(?:回答|查询|给|分析|模式)|只(?:用|看)(?:本地|现有|给定)|"
                   r"\b(?:do not|don't|without|no|never)\s+(?:(?:use|access|search|browse)\s+(?:the\s+)?)?"
                   r"(?:web|internet|online|browsing|search)\b|\b(?:stay offline|offline only|no external sources)\b", re.I)
_PRIVATE = re.compile(r"我的|我(?:们|这边|附件|手头|公司|以前|刚才)|本地|附件|已上传|聊天记录|历史对话|上轮|上次对话|"
                      r"内部|密钥|凭据|患者|身份证|手机号|保密|口令|护照|病历|引用的外部资料|"
                      r"\b(?:my|our|local file|attached|uploaded|internal|private|confidential|this conversation|chat history)\b", re.I)
_SENSITIVE = re.compile(r"https?://|file:|[a-z]:[\\/]|[/\\](?:Users|home|mnt)[/\\]|[^\s@]+@[^\s@]+\.[^\s@]+"
                        r"|(?<!\d)1[3-9]\d{9}(?!\d)|\b[A-Za-z0-9_-]{30,}\b", re.I)
_REQUEST_WORDS = re.compile(r"^(?:(?:给我(?:做)?(?:一份|一个)?|再看一下|分析一下|看一下|请|帮我|查一下|再查|查查|看看|查询|搜索|检索|联网|做一份|整理一下)\s*)+|"
                            r"^(?:please\s+)?(?:look up|search for|check|find|give me(?: an?)?|show me|put together an?)\s+", re.I)
_FOLLOWUP = re.compile(r"(?:请)?(?:再(?:查|看|搜|确认|核实)(?:找|看|一[下遍次])?|刷新(?:一下)?|更新(?:一下|了吗)?|"
                       r"现在呢|今天呢|有更新(?:吗|么)?|怎么样了|(?:那|看看|查)?(?:A股|Ａ股|港股|美股|这周|周末|明天|今天)(?:呢|怎么样|如何)?|"
                       r"(?:(?:报告|看|查)(?:一下)?)?(?:开盘|收盘)(?:呢|怎么样|如何)?)"
                       r"|(?:please )?(?:check again|look again|check once more|refresh(?: it)?|any updates|what about (?:today|tomorrow|this weekend)|"
                       r"and (?:today|tomorrow|this weekend)|what about the (?:open|close))", re.I)
_MARKET = re.compile(r"股市|[AHＡＨ]股|港股|美股|大盘|开盘|收盘|股指|行情|上证|深证|深成|创业板|沪深|"
                         r"\b(?:stock market|market (?:open|close)|NYSE|Nasdaq)\b", re.I)
_MARKET_SCOPE = re.compile(r"[AＡ]股|香港(?:股票|股市)|港股|美国(?:股票|股市)|美股|日本股市|(?<![今明昨])日股|欧洲股市|欧股", re.I)
_CN_INDEX = re.compile(r"上证(?:指数|综指)?|深证成指|深成指|创业板(?:指数|指)?|沪深(?:300)?|科创50")
_SCOPE_KEYWORDS = {"香港股票": "港股", "香港股市": "港股", "美国股票": "美股", "美国股市": "美股",
                   "日本股市": "日股", "欧洲股市": "欧股"}
_MARKET_CLOSE = re.compile(r"收盘|\b(?:close|closing)\b", re.I)
_MARKET_OPEN = re.compile(r"开盘|股市早报|盘前|\b(?:open|opening|morning briefing)\b", re.I)
_DAY_WORDS = re.compile(r"今日|今天|今早|今晚|明天|明日|昨天|\b(?:today|tomorrow|yesterday)\b", re.I)
_TOPIC_FILL = re.compile(r"(?:的)?(?:最新|目前|目前的|现在|当前)(?:的)?|"
                         r"\b(?:what (?:are|is)|how much|any updates|current(?:ly)?|latest|please)\b", re.I)
_US_MARKET = re.compile(r"美股|\b(?:US stock|US market|NYSE|Nasdaq|Dow Jones|S&P)\b", re.I)
_SPECIFIC_FOCUS = re.compile(r"收盘|开盘|明天|周末|\b(?:tomorrow|weekend|open|close)\b", re.I)
_DAY = re.compile(r"今[日天早晚]|明[日天]|昨天|今日|早报|晚报|盘[前中后]|\b(?:today|tomorrow|yesterday)\b", re.I)
_ATTACHMENT_KEYS = ("attachments", "images", "sources", "notices", "memory_evidence", "workspace_evidence_id",
                    "workspace_wait", "workspace_snapshot_id", "auto_report", "feishu_inbound_id")
_URL_STRIP = re.compile(r"https?://[^\s<>\"'，。！？；、（）]+", re.I)
_MAX_PRIOR = 4
PUBLIC_WEB_CHECK_KIND = "dialogue_public_web_check"
PUBLIC_WEB_TOOL = "public.search_web"
PUBLIC_WEB_PLAN_QUERY = "Use the server public verification plan"


@dataclass(frozen=True)
class PublicSearchPlan:
    topic: str
    queries: tuple[str, str]
    date: str | None
    timezone: str
    session: str | None


def no_web(text):
    return bool(_DENY.search(text))


def short_followup(text):
    return bool(_FOLLOWUP.fullmatch(_scope(text)))


def private_web(text):
    return bool(_PRIVATE.search(text) or redact_text(text) != text
                or _SENSITIVE.search(_URL_STRIP.sub("", text)))


def live_public(text):
    return bool(_FRESH.search(text) and _FACT.search(text))


def permits_public_body(body):
    text = body["text"]
    return (body["mode"] == "text" and not any(body.get(key) for key in _ATTACHMENT_KEYS)
            and not no_web(text) and not private_web(text))


def _topic(text):
    # Only a short, single question about an overt public topic is forwarded.
    if len(text) > 120 or "\n" in text or _SENSITIVE.search(text):
        return None
    title = _REQUEST_WORDS.sub("", text.strip()).strip(" ，,。？！?!；;：:")
    title = re.sub(r"有(?:没有|无)?(?:变化|调整|更新)(?:吗|么)?$|[吗么]$|\b(?:has it changed|any changes)$",
                   "", title, flags=re.I).rstrip(" ，,")
    if not title or len(title) > 86 or re.search(r"[，,。！？?!；;\[\]{}<>]", title):
        return None
    return title


def _scope(text):
    return text.strip(" \t\r\n，。！？?!.").casefold()


def _plan(topic, now, focus=""):
    chinese = bool(re.search(r"[\u3400-\u9fff]", topic))
    market = bool(_MARKET.search(topic))
    detail = (_MARKET_SCOPE.search(focus) or _MARKET_SCOPE.search(topic)) if market else None
    market_subject = detail[0] if detail else topic
    timezone = ("America/New_York" if market and _US_MARKET.search(market_subject)
                else "Asia/Shanghai" if chinese else "UTC")
    timing = focus if _DAY.search(focus) else topic
    offset = 1 if re.search(r"明[日天]|\btomorrow\b", timing, re.I) else (
        -1 if re.search(r"昨天|\byesterday\b", timing, re.I) else 0
    )
    date = ((now.astimezone(ZoneInfo(timezone)).date() + timedelta(days=offset)).isoformat()
            if market or _DAY.search(timing) else None)
    session = None
    if market:
        phase = focus if _MARKET_CLOSE.search(focus) or _MARKET_OPEN.search(focus) else topic
        session = ("close" if _MARKET_CLOSE.search(phase) else "open" if _MARKET_OPEN.search(phase) else "latest")
        if chinese:
            selected = detail[0] if detail else ("美股" if _US_MARKET.search(topic) else "A股")
            selected = _SCOPE_KEYWORDS.get(selected, selected).upper().replace("Ａ", "A")
            indexes = list(dict.fromkeys(match[0] for match in _CN_INDEX.finditer(topic)))
            topic = " ".join((selected, *indexes)) if indexes else f"{selected} 指数"
            opening = "收盘" if session == "close" else "开盘"
            other = "实时" if session == "latest" else opening
            primary, wider = f"交易所 {opening}", f"市场行情 {other}"
        else:
            topic = _query_terms(topic)
            session_term = "closing prices" if session == "close" else "opening prices"
            other = "latest index prices" if session == "latest" else session_term
            primary, wider = f"exchange {session_term}", f"market data {other}"
    else:
        topic = _query_terms(topic)
        if re.search(r"周末|\bweekend\b", focus, re.I):
            topic += " 周末" if chinese else " weekend"
        if re.fullmatch(r"(?:天气|预报|时刻表|版本|公告|weather|forecast|schedule|version)", topic, re.I):
            return None
        primary, wider = ("官方公告", "独立报道") if chinese else ("official information", "independent reporting")
    if not topic:
        return None
    stem = f"{date} {topic}" if date else topic
    return PublicSearchPlan(topic, (f"{stem} {primary}", f"{stem} {wider}"), date, timezone, session)


def _query_terms(topic):
    terms = _DAY_WORDS.sub(" ", topic)
    terms = _TOPIC_FILL.sub(" ", terms)
    terms = re.sub(r"的(?=开放|营业|天气|时刻表)|(?:是多少|怎么样|多少|如何|几点)$", " ", terms.strip())
    return " ".join(terms.split())


async def search_plan(dialogue, actor, conversation, entry, now, rows=None):
    body = entry["body"]
    if conversation["kind"] not in {"dara", "ordinary"} or not permits_public_body(body):
        return None
    current = body["text"]
    topic = _topic(current) if live_public(current) else None
    if topic:
        return _plan(topic, now)
    focus = _scope(current)
    if not short_followup(current):
        return None
    if rows is None:
        _, rows = await dialogue.store.page(actor, conversation["id"], before=entry["position"], limit=_MAX_PRIOR)
    # An explicit anchor takes precedence over the latest turn. Only inspect the
    # quoted turn. Implicit follow-ups can skip a short, recognized refinement.
    if body.get("reply_to"):
        parent = await dialogue.parent(actor, conversation, body["reply_to"])
        rows = [parent] if parent else []
    for row in rows[:_MAX_PRIOR]:
        if row["kind"] != "turn" or not permits_public_body(row["body"]):
            break
        previous = row["body"]["text"]
        if live_public(previous) and (topic := _topic(previous)):
            if _MARKET_SCOPE.search(focus) and not _MARKET.search(topic):
                break
            try:
                task = await dialogue.tasks.get(actor.scope_id, row["task_id"])
                if task.status != TaskStatus.SUCCEEDED or task.actor_id != actor.actor_id:
                    break
                if now - task.created_at > timedelta(hours=24):
                    break
                await dialogue.check_task(actor, task)
            except NotFound:
                break
            return _plan(topic, now, focus)
        previous_focus = _scope(previous)
        if not short_followup(previous):
            break
        if _SPECIFIC_FOCUS.search(previous_focus) and not _SPECIFIC_FOCUS.search(focus):
            focus = previous_focus + " " + focus
        if _MARKET_SCOPE.search(previous_focus) and not _MARKET_SCOPE.search(focus):
            focus = previous_focus + " " + focus
    return None
