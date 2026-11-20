"""Retrieve and verify quotations from a single PDF text layer."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

import pymupdf as fitz
from pydantic import BaseModel

from app.ai.grounded_layout import Passage, page_passages, verify_passage
from app.ai.grounded_questions import explicit_question_evidence
from app.ai.summarizer import ACTION_MARKERS, DATE_PATTERNS, DECISION_MARKERS, RISK_MARKERS

CANNOT_ANSWER = "I can't answer based on the document."
MAX_PAGES = 2_000
MAX_TEXT_CHARS = 2_000_000
MAX_QUOTE_CHARS = 800
_FACT_QUESTION = re.compile(
    r"(what|who|when)\s+(is|are|was|were)\s+(?:the\s+)?([\w][\w /&()'-]{0,149})",
    re.IGNORECASE,
)
_OVERVIEW_QUESTION = re.compile(
    r"(?:summarize (?:this|the) document|"
    r"what is (?:the executive summary|an overview) of (?:this|the) (?:[\w-]+ )?(?:document|report))",
    re.IGNORECASE,
)
_UNKNOWN_VALUE = re.compile(
    r"^(?:(?:no|not|never|none|unknown|unavailable|undisclosed|unconfirmed|pending|see|refer)\b|"
    r"n/?a\b|tbd\b|to be (?:confirmed|determined|announced)\b)",
    re.IGNORECASE,
)
_CONDITIONAL_VALUE = re.compile(
    r"\b(?:subject to (?:\w+\s+){0,5}(?:approval|confirmation)|"
    r"pending (?:\w+\s+){0,5}(?:approval|confirmation)|"
    r"(?:has|have) not (?:yet )?been (?:approved|confirmed))\b",
    re.IGNORECASE,
)
_MARKERS = (
    ("Risks mentioned", RISK_MARKERS),
    ("Actions mentioned", ACTION_MARKERS),
    ("Decisions mentioned", DECISION_MARKERS),
)
_BUDGETS = {"short": 3, "medium": 6, "long": 10, "detailed": 24}


class GroundedInputError(ValueError):
    """The requested document or scope cannot be processed."""


class PageQuote(BaseModel):
    page: int
    quote: str


class GroundedAnswer(BaseModel):
    answer: str
    citations: list[PageQuote]


class ReportSection(BaseModel):
    title: str
    citations: list[PageQuote]


class GroundedReport(BaseModel):
    page_count: int
    pages_reviewed: int
    textless_pages: list[int]
    sections: list[ReportSection]


@contextmanager
def _open_pdf(data: bytes) -> Iterator[fitz.Document]:
    try:
        pdf = fitz.open(stream=data, filetype="pdf")
    except (fitz.FileDataError, ValueError) as error:
        raise GroundedInputError("Upload a readable PDF.") from error
    with pdf:
        if not pdf.is_pdf or len(pdf) == 0:
            raise GroundedInputError("Upload a readable PDF.")
        if pdf.needs_pass:
            raise GroundedInputError("Unlock the PDF before analyzing it.")
        if len(pdf) > MAX_PAGES:
            raise GroundedInputError(f"Analyze a PDF with at most {MAX_PAGES:,} pages.")
        yield pdf


def _page_numbers(scope: str, count: int) -> list[int]:
    scope = scope.strip().lower()
    if scope in {"", "all", "*"}:
        return list(range(1, count + 1))
    pages: set[int] = set()
    for span in scope.split(","):
        match = re.fullmatch(r"([0-9]{1,4})(?:\s*-\s*([0-9]{1,4}))?", span.strip())
        if not match:
            raise GroundedInputError("Use a page range such as 1-3, 5, or all.")
        first = int(match[1])
        last = int(match[2] or first)
        if not 1 <= first <= last <= count:
            raise GroundedInputError(f"Choose pages between 1 and {count}.")
        pages.update(range(first, last + 1))
    return sorted(pages)


def _read_passages(pdf: fitz.Document, pages: list[int]) -> tuple[list[Passage], list[int]]:
    passages = []
    textless = []
    chars = 0
    for page in pages:
        evidence = page_passages(pdf[page - 1])
        chars += sum(len(passage.text) for passage in evidence)
        if chars > MAX_TEXT_CHARS:
            raise GroundedInputError("The text layer is too large. Choose a smaller page range.")
        passages.extend(evidence)
        if not evidence:
            textless.append(page)
    return passages, textless


def _verified_quotes(pdf: fitz.Document, passages: list[Passage], limit: int) -> list[PageQuote]:
    """Read the cited page again and require the whole quotation to be present."""
    verified = []
    page_text: dict[int, str] = {}
    for passage in passages:
        if verify_passage(pdf, passage, page_text):
            verified.append(PageQuote(page=passage.page, quote=passage.text))
            if len(verified) == limit:
                break
    return verified


def _report_candidates(passages: list[Passage], pages: list[int], limit: int) -> list[Passage]:
    eligible = [
        passage
        for passage in passages
        if 15 <= len(passage.text) <= MAX_QUOTE_CHARS
        and len(passage.text.split()) >= 3
        and not passage.in_example
        and passage.complete
    ]
    frequencies = Counter(p.text.casefold() for p in eligible)

    def rank(passage: Passage) -> tuple[int, int, int]:
        text = passage.text
        marked = any(pattern.search(text) for _, pattern in _MARKERS)
        return (frequencies[text.casefold()], -int(marked), -min(len(text), 180))

    ranked = sorted(eligible, key=rank)
    page_positions = {page: position for position, page in enumerate(pages)}
    buckets: dict[int, Passage] = {}
    seen = set()
    for passage in ranked:
        bucket = page_positions[passage.page] * min(limit, len(pages)) // len(pages)
        folded = passage.text.casefold()
        if bucket not in buckets and folded not in seen:
            buckets[bucket] = passage
            seen.add(folded)

    # Give each part of the document a chance before filling spare slots.
    candidates = [buckets[key] for key in sorted(buckets)]
    for passage in ranked:
        folded = passage.text.casefold()
        if folded not in seen:
            candidates.append(passage)
            seen.add(folded)
    return candidates


def _fact_evidence(question: str, passages: list[Passage]) -> list[Passage]:
    match = _FACT_QUESTION.fullmatch(question)
    if not match:
        return []
    kind, verb, field = match.groups()
    # Require an explicit subject/value relation. Related keywords are insufficient.
    relation = rf"\s+{verb}\s+" if verb.lower() in {"was", "were"} else rf"(?:\s*:\s+|\s+{verb}\s+)"
    fact = re.compile(rf"(?:the\s+)?{re.escape(field)}{relation}(.+)", re.IGNORECASE)
    values: dict[str, list[Passage]] = {}
    for passage in passages:
        if passage.in_example or passage.cells:
            continue
        relation_match = fact.fullmatch(passage.text)
        if not relation_match:
            continue
        value = relation_match[1].rstrip(".!?").strip()
        if (
            not value
            or len(passage.text) > MAX_QUOTE_CHARS
            or _UNKNOWN_VALUE.match(value)
            or _CONDITIONAL_VALUE.search(value)
            or "?" in passage.text
            or (kind.lower() == "when" and not DATE_PATTERNS.search(value))
            or (kind.lower() == "who" and not re.fullmatch(r"[^\W\d_][\w .,&'’-]{0,119}", value))
        ):
            return []
        values.setdefault(value.casefold(), []).append(passage)
    return next(iter(values.values())) if len(values) == 1 else []


def answer_pdf(data: bytes, question: str) -> GroundedAnswer:
    question = " ".join(question.strip().removesuffix("?").removesuffix(".").split())
    with _open_pdf(data) as pdf:
        pages = list(range(1, len(pdf) + 1))
        passages, _ = _read_passages(pdf, pages)
        if _OVERVIEW_QUESTION.fullmatch(question):
            citations = _verified_quotes(pdf, _report_candidates(passages, pages, 3), 3)
        else:
            evidence = explicit_question_evidence(question, passages) or _fact_evidence(
                question, passages
            )
            citations = _verified_quotes(
                pdf, [passage for passage in evidence if len(passage.text) <= MAX_QUOTE_CHARS], 1
            )

        return GroundedAnswer(
            answer="\n\n".join(c.quote for c in citations) or CANNOT_ANSWER,
            citations=citations,
        )


def report_pdf(
    data: bytes, scope: str, depth: Literal["short", "medium", "long", "detailed"]
) -> GroundedReport:
    with _open_pdf(data) as pdf:
        pages = _page_numbers(scope, len(pdf))
        passages, textless = _read_passages(pdf, pages)
        limit = _BUDGETS[depth]
        citations = _verified_quotes(pdf, _report_candidates(passages, pages, limit), limit)
        sections: dict[str, list[PageQuote]] = {
            "Key passages": [],
            **{title: [] for title, _ in _MARKERS},
        }
        for citation in sorted(citations, key=lambda c: c.page):
            title = next(
                (title for title, marker in _MARKERS if marker.search(citation.quote)),
                "Key passages",
            )
            sections[title].append(citation)
        return GroundedReport(
            page_count=len(pdf),
            pages_reviewed=len(pages),
            textless_pages=textless,
            sections=[
                ReportSection(title=title, citations=quotes)
                for title, quotes in sections.items()
                if quotes
            ],
        )
