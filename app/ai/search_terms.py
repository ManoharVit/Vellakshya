"""Use identical lexical normalization for queries and indexes, preserving raw evidence."""

from __future__ import annotations

import re
import unicodedata

from app.ai.section_evidence import terms

_WORD = re.compile(r"[^\W\d_]+")
_STABLE_S = {"corpus", "analysis", "status", "basis", "focus"}
_IRREGULAR = {
    "corpora": "corpus",
    "indices": "index",
    "matrices": "matrix",
    "analyses": "analysis",
    "criteria": "criterion",
    "children": "child",
    "people": "person",
}


def lexical_tokens(text: str) -> list[str]:
    result = []
    for word in _WORD.findall(unicodedata.normalize("NFKC", text).casefold()):
        if not terms(word):
            continue
        word = _IRREGULAR.get(word, word)
        if word.endswith("sses"):
            word = word[:-2]
        elif len(word) > 4 and word.endswith("ies"):
            word = word[:-3] + "y"
        elif (
            len(word) > 3
            and word.endswith("s")
            and not word.endswith("ss")
            and word not in _STABLE_S
        ):
            word = word[:-1]
        if len(word) > 5 and word.endswith("ing"):
            word = word[:-3]
        elif len(word) > 5 and word.endswith("ed"):
            word = word[:-2]
        result.append(word)
    return result
