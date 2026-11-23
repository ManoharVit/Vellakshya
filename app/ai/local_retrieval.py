"""Deterministic local vectors and verified extractive answer helpers."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Sequence

from pydantic import BaseModel, Field

from app.ai.embeddings import generate_deterministic_embedding
from app.ai.grounded_layout import Passage

EMBED_MODEL = "local-deterministic-hash-v1"


class Selection(BaseModel):
    ids: list[int] = Field(max_length=6)


class EmbeddingInputTooLong(ValueError):
    """Retained for compatibility with earlier prepared-index payloads."""


def embed(texts: list[str], *, query: bool = False) -> list[list[float]]:
    prefix = "query" if query else "document"
    return [generate_deterministic_embedding(f"{prefix}: {text}", dim=64) for text in texts]


_QUESTION_WORDS = {
    "what",
    "which",
    "where",
    "when",
    "does",
    "that",
    "this",
    "from",
    "with",
    "have",
    "could",
    "would",
    "should",
    "document",
    "please",
    "exact",
    "charged",
    "based",
}
_WORD = re.compile(r"[^\W\d_]+")


def _focus(text: str) -> set[str]:
    return {
        word[:-1] if word.endswith("s") and len(word) > 4 else word
        for word in _WORD.findall(text.casefold())
        if len(word) > 3 and word not in _QUESTION_WORDS
    }


class QuotedAnswer(BaseModel):
    id: int
    quote: str = Field(min_length=5, max_length=450)


class VerifiedAnswers(BaseModel):
    answers: list[QuotedAnswer] = Field(max_length=3)


def source_span(quote: str, source: str) -> str | None:
    """Bind normalized PDF ligatures/line-wrap hyphens to the original source span."""

    def canonical(text: str) -> tuple[str, list[int]]:
        chars, positions = [], []
        for index, char in enumerate(text):
            for expanded in unicodedata.normalize("NFKC", char):
                chars.append(expanded)
                positions.append(index)
        value = "".join(chars)
        excluded: set[int] = set()
        for match in re.finditer(r"(?<=[^\W\d_])[‐‑-]\s+(?=[^\W\d_])", value):
            excluded.update(range(match.start(), match.end()))
        result: list[str] = []
        offsets: list[int] = []
        for index, char in enumerate(value):
            if index in excluded:
                continue
            if char.isspace():
                if not result or result[-1] == " ":
                    continue
                char = " "
            result.append(char)
            offsets.append(positions[index])
        if result and result[-1] == " ":
            result.pop()
            offsets.pop()
        return "".join(result), offsets

    needle, _ = canonical(quote)
    text, positions = canonical(source)
    start = text.find(needle) if needle else -1
    if start < 0:
        return None
    return source[positions[start] : positions[start + len(needle) - 1] + 1]


def _asks_for_name(question: str) -> bool:
    return bool(
        re.search(r"\b(?:who|name|named|title|called|acronym|abbreviation)\b", question, re.I)
    )


def _has_requested_count(question: str, quote: str) -> bool:
    """A quantity must label the requested entity, rather than an unrelated identifier."""
    match = re.search(r"\b(?:how many|number of)\s+(.+)", question, re.I)
    if match is None:
        return True
    target = re.split(
        r"\b(?:apply|applies|make|makes|are|were|does|do|did|can|must|should|will|would|have|has|after|before|until|during|in|under|for|to)\b",
        match[1],
        maxsplit=1,
        flags=re.I,
    )[0]

    def terms_of(text: str) -> set[str]:
        terms = set()
        for word in _WORD.findall(text.casefold()):
            if word in {
                "the",
                "of",
                "to",
                "in",
                "up",
                "make",
                "many",
                "number",
                "how",
                "is",
                "are",
                "a",
                "an",
            }:
                continue
            if word.endswith("sses"):
                word = word[:-2]
            elif word.endswith("ies"):
                word = word[:-3] + "y"
            elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
                word = word[:-1]
            terms.add(word)
        return terms

    target_words = _WORD.findall(target)
    terms = terms_of(target_words[-1]) if target_words else set()
    if not terms:
        return False
    number = re.compile(
        r"(?<![\w./-])(?:\d+(?:,\d{3})*|zero|one|two|three|four|five|six|seven|eight|nine|ten|"
        r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|"
        r"thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|billion|dozen)"
        r"(?!\w|[./-]\d)",
        re.I,
    )
    for clause in re.split(r"[;|]|(?<=[.!?])\s+(?=[A-Z])", quote):
        for quantity in number.finditer(clause):
            prefix = clause[: quantity.start()]
            if re.search(
                r"\b(?:standard|reference|section|chapter|figure|table|version|model|revision|ISBN|DOI)"
                r"(?:\s+[A-Z]+)?\s*$",
                prefix,
                re.I,
            ):
                continue
            code = re.search(r"\b([A-Z]{2,12})\s*$", prefix)
            if code and code[1] not in {"TOTAL", "COUNT", "NUMBER", "ARE", "IS", "OF"}:
                continue
            before = " ".join(prefix.split()[-4:])
            after = " ".join(clause[quantity.end() :].split()[:8])
            if terms & terms_of(after):
                return True
            if re.search(
                r":\s*$|\b(?:is|are|was|were|totals?|numbers?)\s*$", prefix, re.I
            ) and terms & terms_of(before):
                return True
    return False


def answer_shape_valid(question: str, source: Passage) -> bool:
    quote = " ".join(source.text.split())
    title_text = re.sub(r"^(?:[A-Z]|\d+)[.)]\s*", "", quote)
    title_words = re.findall(r"[^\W\d_]+", title_text)
    title_only = bool(title_words) and all(
        w[0].isupper() or w.lower() in {"of", "the", "and", "in", "for"} for w in title_words
    )
    if (
        title_only
        and not _asks_for_name(question)
        and not re.search(r"[.:;]", title_text.strip(" ."))
    ):
        return False
    if quote not in source.text or (quote == source.heading and not _asks_for_name(question)):
        return False
    # An exact header match is not an answer. Keep labeled fields and table cells.
    if (
        not source.cells
        and not _asks_for_name(question)
        and not Passage(source.page, quote).complete
        and not re.match(r"^[\w][\w &()/.-]{0,65}:\s+\S", quote)
    ):
        return False
    if "?" in quote and not re.search(r"\b(?:questions|examples|prompts)\b", question, re.I):
        return False
    if re.search(r"\b(?:fee|cost|price|salary|tuition)\b", question, re.I):
        if not re.search(r"[$₹€£]|\b(?:dollars?|rupees?|credits?|free|no charge)\b", quote, re.I):
            return False
    if not _has_requested_count(question, quote):
        return False
    return True


def select_answers(question: str, passages: Sequence[Passage]) -> list[Passage]:
    passages = [
        p
        for p in passages
        if p.text
        and (p.text != p.heading or _asks_for_name(question))
        and not p.in_example
        and (not p.text[0].islower() or ":" in p.text)
        and (
            p.complete
            or p.cells
            or _asks_for_name(question)
            or re.match(r"^[\w][\w &()/.-]{0,65}:\s+\S", p.text)
        )
    ]
    if not passages:
        return []

    list_question = bool(re.search(r"\b(?:list|all|what are|which are)\b", question, re.I))
    answer_limit = 3 if list_question else 1
    focus = _focus(question)
    ranked = [
        passage
        for passage in passages
        if answer_shape_valid(question, passage) and focus & _focus(passage.text)
    ]
    ranked.sort(
        key=lambda passage: (
            len(focus & _focus(passage.text)) / math.sqrt(max(1, len(passage.text.split()))),
            -len(passage.text),
        ),
        reverse=True,
    )
    return ranked[:answer_limit]
