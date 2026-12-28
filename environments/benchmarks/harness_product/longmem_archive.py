"""Index only archived evidence. The V2 plugin is invoked before the upstream fixed reader."""
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
from math import log1p
from pathlib import Path
import re
from types import SimpleNamespace

from harness.contracts import MemoryKind, MemoryRecord, MemoryStatus
from harness.storage.memory_store import InMemoryMemoryStore

from .personal_m1_inputs import fact_summary
from .archive_terms import _chunks, _source_terms

_STOP = frozenset("what where which when that have were from with time after before about next this which "
                  "would could there into first last many been their between then during does please how".split())


def archived_summary(text):
    header, sep, body = text.partition("\n")
    if not sep or not header.startswith("Historical session "):
        return fact_summary(text)
    prefix = header[:64] + " "
    updates = [" ".join(line[6:].split()) for line in body.splitlines() if line.startswith("User: ")]
    # Share the preview across user turns. A lengthy first turn should not
    # hide a later correction. Full text and original timestamps remain intact.
    if len(updates) > 1 and len(" ".join(updates)) > 280 - len(prefix):
        room = 280 - len(prefix) - len(updates) + 1
        if room >= 2 * len(updates):
            width = room // len(updates)
            return prefix + " ".join(u if len(u) <= width else u[:width - 1] + "…" for u in updates)
    return (prefix + fact_summary(text))[:280]


def archived_tags(text):
    """Make the original session date searchable by the product's ISO day filter."""
    tags = _source_terms(text)
    stamp = re.match(r"Historical session \d+, (\d{4}/\d{2}/\d{2})\b", text)
    if stamp:
        try:
            day = datetime.strptime(stamp[1], "%Y/%m/%d").date()
        except ValueError:
            return tags
        return [day.isoformat(), *tags[:15]]
    return tags


def terms(query):
    return list(dict.fromkeys(w for w in re.findall(r"[^\W_]{3,48}", query.casefold()) if w not in _STOP))[:24]


RETRIEVALS = ("tags", "distinct_tags", "body_bm25", "phrase_bm25")
_BODY_WORD = re.compile(r"[^\W_]{3,48}|\b\d{1,2}\b")


def _body_words(text):
    return (w for w in _BODY_WORD.findall(text.casefold()) if w not in _STOP)


_SEQUENCE = re.compile(r"\b(?:workflows?|sequence|chronolog\w*|step by step|in (?:what )?order)\b", re.I)
_PAGE = re.compile(r"Browser session (\d+), step (\d+)(?: \(part 1\))?\nRootWebArea ['\"](.+?)['\"](?:,|\n|$)")


def _workflow_evidence(records, bodies, question, limit):
    """Prefer a sequence of page transitions within one authorized browser history."""
    if limit < 3 or not _SEQUENCE.search(question):
        return []
    words = set(_body_words(question))
    sessions, times = {}, Counter()
    for record in records:
        page = _PAGE.match(bodies[record.content_ref][0])
        if not page:
            continue
        session, step, title = page.groups()
        overlap = set(_body_words(title)) & words
        sessions.setdefault(int(session), []).append((int(step), title, overlap, record))
    for pages in sessions.values():
        times.update(set().union(*(p[2] for p in pages)))
    weights = {w: log1p((len(sessions) - n + .5) / (n + .5)) for w, n in times.items()}
    def relevance(hits):
        return sum(weights[w] for w in sorted(hits))
    best = None
    for session, pages in sessions.items():
        unique = {}
        for page in sorted(pages, key=lambda p: p[0]):
            unique.setdefault(page[1], page)
        pages = list(unique.values())
        hits = set().union(*(p[2] for p in pages))
        if len(hits) < 2 or len(pages) < 2 or max(len(p[2]) for p in pages) < 2:
            continue
        rank = (relevance(hits), max(relevance(p[2]) for p in pages), session)
        if best is None or rank > best[0]:
            best = rank, pages
    if best is None:
        return []
    pages = best[1]
    # Include the next transition after a topical page, even if its name isn't in the question.
    # Do not let overlapping snapshots of the same page occupy the entire reader window.
    anchors = sorted((i for i, p in enumerate(pages) if p[2]),
                     key=lambda i: (-relevance(pages[i][2]), i))
    discriminating = {w for w, n in times.items() if n * 2 <= len(sessions)}
    end = max((i for i in anchors if pages[i][2] & discriminating), default=anchors[0])
    chosen = [end]
    headings = []
    for i in anchors:
        if i == end and len(anchors) > 1:
            continue
        words = set(_body_words(pages[i][1].split(" | ", 1)[0]))
        if words and any(min(len(prev),len(words)) >= 2 and
                         (prev <= words or words <= prev) for prev in headings):
            continue
        headings.append(words)
        for j in (i, i + 1):
            if j < len(pages) and j not in chosen:
                chosen.append(j)
        if len(chosen) >= limit:
            break
    if len(chosen) < limit:
        nearby = [j for j in range(len(pages)) if j not in chosen]
        chosen.extend(sorted(nearby, key=lambda j: min(abs(j - i) for i in anchors)))
    return [pages[i][3] for i in sorted(chosen[:limit])]


def _rank_bodies(records, bodies, question, limit, *, phrases=False):
    """Rank current archive entries only. Count each distinct observation once, newest first."""
    labels = set()
    if phrases:
        # Formatting instructions remain in the reader's question, outside retrieval.
        question = re.sub(r"\s+(?:Mark )?your final answer\b[^\n]*\\boxed\{\}\.?\s*$", "", question, flags=re.I)
        labels = {label.casefold() for label in re.findall(r'"([^"\n]{3,120})"', question)
                  if len(set(_body_words(label))) > 1}
        route = _workflow_evidence(records, bodies, question, limit)
        if len(route) == limit:
            return route
    query = set(_body_words(question))
    if not query:
        return []
    seen, candidates = set(), []
    frequency = Counter()
    total = 0
    for record in records:
        # The browser session, step and part are display metadata, not evidence.
        content = bodies[record.content_ref][0].partition("\n")[2]
        if content in seen:
            continue
        seen.add(content)
        words = list(_body_words(content))
        total += len(words)
        common = Counter(word for word in words if word in query)
        if common:
            frequency.update(common.keys())
            candidates.append((record, common, len(words)))
    if not candidates:
        return []
    average = total / len(seen)
    idf = {word: log1p((len(seen) - n + 0.5) / (n + 0.5)) for word, n in frequency.items()}

    def score(item):
        _, hits, length = item
        # Standard BM25 k1=1.2 and b=0.75. Stable ties preserve the store's ordering.
        norm = 1.2 * (0.25 + 0.75 * length / average)
        lexical = sum(idf[word] * (2.2 * count) / (count + norm) for word, count in hits.items())
        if labels:
            content = bodies[item[0].content_ref][0].partition("\n")[2].casefold()
            return sum(label in content for label in labels), lexical
        return 0, lexical

    candidates.sort(key=score, reverse=True)
    ranked = [r for r, _, _ in candidates[:limit]]
    if phrases and route:
        shown = {bodies[r.content_ref][0].partition("\n")[2] for r in route}
        return (route + [r for r in ranked if bodies[r.content_ref][0].partition("\n")[2] not in shown])[:limit]
    return ranked


class ArchiveIndex:
    """One unshared in-memory store per haystack. No questions or answers at insert time."""
    def __init__(self, limit=5, screenshots=None, *, retrieval="tags"):
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("limit must be 1..20")
        if retrieval not in RETRIEVALS or (retrieval != "tags" and screenshots is not None):
            raise ValueError("only tags supports screenshot retrieval")
        self.retrieval = retrieval
        self.limit = limit
        self.screenshots = Path(screenshots).resolve(strict=True) if screenshots else None
        self.store = InMemoryMemoryStore(SimpleNamespace(lock=asyncio.Lock()))
        self.bodies = {}
        self.seen = set()

    async def add(self, title, body, image=None):
        key = str(len(self.bodies))
        at = datetime(2000, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=len(self.bodies))
        record = MemoryRecord(scope_id="archive", source_ref="user:archive", kind=MemoryKind.FACT,
                              status=MemoryStatus.CONFIRMED, content_ref=key, summary=title,
                              tags=_source_terms(body), created_at=at, updated_at=at)
        await self.store.put(record)
        self.bodies[key] = (body, image)

    async def insert(self, trajectory):
        key = trajectory["id"]
        if key in self.seen:
            raise ValueError("duplicate trajectory")
        ordinal = len(self.seen) + 1
        self.seen.add(key)
        for step, state in enumerate(trajectory["states"]):
            tree = state.get("accessibility_tree") or ""
            image = None
            if self.screenshots and state.get("screenshot"):
                image = (self.screenshots / state["screenshot"]).resolve(strict=True)
                if not image.is_relative_to(self.screenshots) or image.suffix.lower() != ".png" or not image.is_file():
                    raise ValueError("unexpected screenshot path")
            if not tree.strip() and not image:
                continue
            title = f"Browser session {ordinal}, step {step}"
            for label, body in _chunks(title, tree or "Screenshot"):
                await self.add(label, body, image)

    async def query(self, question):
        filters = dict(now=datetime.now(timezone.utc), kinds=[MemoryKind.FACT],
                       statuses=[MemoryStatus.CONFIRMED], source_ref="user:archive")
        if self.retrieval in ("body_bm25", "phrase_bm25"):
            records = await self.store.list("archive", limit=len(self.bodies), **filters)
            records = _rank_bodies(records, self.bodies, question, self.limit, phrases=self.retrieval == "phrase_bm25")
        else:
            words = terms(question)
            if not words:
                return []
            # Same authorized ranking as tags. Look past duplicates before
            # applying the reader's cap. No full-text tokenization at query time.
            distinct = self.retrieval == "distinct_tags"
            records = await self.store.search("archive", " ".join(words),
                                              limit=len(self.bodies) if distinct else self.limit, **filters)
            if distinct:
                unique = {}
                for record in records:
                    content = self.bodies[record.content_ref][0].partition("\n")[2]
                    unique.setdefault(content, record)
                    if len(unique) == self.limit:
                        break
                records = unique.values()
        context, shown = [], set()
        for record in records:
            body, image = self.bodies[record.content_ref]
            context.append({"type": "text", "value": body})
            if image and image not in shown:
                shown.add(image)
                context.append({"type": "image", "value": str(image)})
        return context


def register(upstream):
    """Call register(memory_modules.memory) before building a dara_archive config."""
    if "dara_archive" in upstream.MEMORY_TYPES:
        return upstream.MEMORY_TYPES["dara_archive"]

    @upstream.register_memory
    class DaraArchive(upstream.Memory):
        memory_type = "dara_archive"

        def __init__(self, memory_params):
            super().__init__(memory_params)
            self.index = ArchiveIndex(memory_params.get("limit", 5), memory_params.get("screenshots"),
                                      retrieval=memory_params.get("retrieval", "tags"))

        def insert(self, trajectory):
            asyncio.run(self.index.insert(trajectory))

        def query(self, query, query_image=None):
            if query_image:
                raise ValueError("this plugin currently selects records by text query only")
            return asyncio.run(self.index.query(query))

    return DaraArchive
