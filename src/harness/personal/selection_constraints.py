"""Deterministic evidence matching for bounded recommendation candidates."""
import re


_EQUIVALENTS = (
    ("综述", "survey", "systematic review", "literature review"),
    ("预印本", "preprint", "pre-print"),
    ("入门", "beginner", "introductory", "introductory level", "entry level"),
    ("免费", "free of charge", "no fee", "free admission"),
    ("无障碍", "wheelchair accessible", "wheelchair-accessible"),
    ("线上", "在线", "online", "virtual"),
    ("线下", "现场", "in person", "in-person", "on site"),
    ("篮球", "basketball"),
    ("骑行", "cycling"),
)
_ALIASES = {value: group for group in _EQUIVALENTS for value in group}
_HAN = re.compile(r"[\u3400-\u9fff]")


_NEGATED = re.compile(r"(?:\b(?:not|no|never|without)\b(?:\s+\w+){0,2}\s+|"
                      r"(?:非|不支持|不提供|没有|无|禁止|不适合|不属于)\s*)$")


def matching_terms(terms, text, *, affirmative=False):
    folded = " ".join(text.casefold().split())

    def contains(term):
        pattern = re.escape(term)
        if term.isascii():
            pattern = r"(?<![a-z0-9_-])" + pattern + r"(?![a-z0-9_-])"
        return any(not affirmative or not _NEGATED.search(folded[max(0, match.start() - 36):match.start()])
                   for match in re.finditer(pattern, folded))

    return tuple(term for term in terms if any(contains(v) for v in _ALIASES.get(term, (term,))))


def permits_candidate(text, *, required=(), excluded=()):
    if required and not matching_terms(required, text, affirmative=True):
        return False
    if matching_terms(excluded, text):
        return False
    # No controlled equivalent and no comparable text: absence of a match
    # does not establish compliance with a hard exclusion.
    return all(term in _ALIASES or (bool(re.search(r"[a-z]", text, re.I)) if term.isascii() else _HAN.search(text))
               for term in excluded)
