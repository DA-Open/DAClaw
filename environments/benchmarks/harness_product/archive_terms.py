"""Shared indexing of public observations without importing model clients."""
from collections import Counter
import re

_INDEX_WORD = re.compile(r"[^\W_]{4,}", re.UNICODE)
_INDEX_COMMON = frozenset(
    "about archived browser button click content description from have heading link menu more navigation "
    "open page region search section select selected step text that their then there they this view when "
    "where which will with your pinned temporary".split()
)


def _term_counts(payload):
    return Counter(word for word in _INDEX_WORD.findall(payload.casefold())
                   if 4 <= len(word) <= 48 and not word.isdecimal() and word not in _INDEX_COMMON)


def _source_terms(body, source_tags=(), *, personal_activity=False):
    # Count terms within this source chunk only. The question and the judge
    # never enter the import. Tags are private to this isolated account.
    title, _, payload = body.partition("\n")
    words = _term_counts(payload)
    declared = []
    for raw in source_tags:
        visible = raw.lstrip("#")
        split = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", visible)
        declared.extend([visible.casefold(), *re.findall(r"[^\W_]{3,}", split.casefold())])
    priority = list(dict.fromkeys(declared))[:8]
    indexed = list(dict.fromkeys([*priority, *sorted(words, key=lambda word: (-words[word], word))]))[:16]
    if not personal_activity:
        return indexed
    if " public event at " in title and payload.startswith("Observed public action: "):
        payload = payload.partition("\n")[2].partition("\n")[2]
        payload = payload.removeprefix("Visible event tags: ")
        payload = re.sub(r"(?m)^(?:authored|observed) post \w+: ", "", payload)
    elif title.endswith("user turns in one conversation)"):
        payload = re.sub(r"(?m)^User turn \d+: ", "", payload)
    else:
        return indexed
    # Replace only generated attribution words, keeping every previously
    # searchable subject and hashtag. Never remove provenance from a read.
    terms = _term_counts(payload)
    kept = [word for word in indexed if word in priority or word in terms]
    return list(dict.fromkeys([*kept, *(word for word, _ in terms.most_common())]))[:16]


def _chunks(title, body):
    for offset in range(0, len(body), 3300):
        data = body[offset:offset + 3300]
        part = title if len(body) <= 3300 else f"{title} (part {1 + offset // 3300})"
        yield part[:270], part + "\n" + data
