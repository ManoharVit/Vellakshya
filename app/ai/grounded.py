"""Retrieve and verify quotations from a single PDF text layer."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

import pymupdf as fitz
from pydantic import BaseModel, Field

from app.ai import grounded_summary
from app.ai.grounded_layout import Passage, page_passages, summary_passages, verify_passage
from app.ai.summarizer import ACTION_MARKERS, DATE_PATTERNS, DECISION_MARKERS, RISK_MARKERS
from app.ai.table_evidence import table_overview

CANNOT_ANSWER = "I can't answer based on the document."
MAX_PAGES = 2_000
MAX_TEXT_CHARS = 2_000_000
MAX_QUOTE_CHARS = 800
_FACT_QUESTION = re.compile(
    r"(what|who|when)\s+(is|are|was|were)\s+(?:the\s+)?([\w][\w /&()'-]{0,149})",
    re.IGNORECASE,
)
_OVERVIEW_QUESTION = re.compile(
    r"(?:summari[sz]e (?:this|the) (?:pdf|document|file|report)|"
    r"explain (?:this|the) (?:pdf|document|file|report)(?: in plain english)?|"
    r"what is (?:this|the) (?:pdf|document|file|report) about|"
    r"what is (?:the executive summary|an overview) of (?:this|the) (?:[\w-]+ )?(?:document|report))",
    re.IGNORECASE,
)
_PAGE_SUMMARY_QUESTION = re.compile(
    r"(?:"
    r"summari[sz]e\s+(?:(?:only|the)\s+)*pages?\s+|"
    r"(?:(?:give|show)\s+me\s+)?(?:a\s+|the\s+)?summary\s+of\s+"
    r"(?:(?:only|the)\s+)*pages?\s+"
    r"|what(?:'s|s|\s+is)\s+(?:in|on)\s+pages?\s+"
    r"|(?:show|tell)\s+me\s+(?:what(?:'s|s|\s+is)\s+)?"
    r"(?:in|on)\s+pages?\s+"
    r"|explain\s+pages?\s+"
    r")"
    r"(?P<scope>[0-9]{1,4}(?:\s*(?:-|to)\s*[0-9]{1,4})?"
    r"(?:\s*,\s*[0-9]{1,4}(?:\s*(?:-|to)\s*[0-9]{1,4})?)*)"
    r"(?:\s+only)?"
    r"(?:\s+(?:of|from)\s+(?:this|the)\s+(?:pdf|document|file|report))?",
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


class ReportFinding(BaseModel):
    text: str
    citations: list[PageQuote]


class GroundedReport(BaseModel):
    page_count: int
    pages_reviewed: int
    textless_pages: list[int]
    sections: list[ReportSection]
    findings: list[ReportFinding] = Field(default_factory=list)
    ocr_pages: list[int] = Field(default_factory=list)
    summary_mode: str = "extractive"
    evidence_pages: list[int] = Field(default_factory=list)
    findings_pages: list[int] = Field(default_factory=list)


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


def summary_scope(question: str) -> str | None:
    """Return the requested report scope for explicit summary prompts."""
    normalized = " ".join(question.strip().rstrip("?.!").split())
    if _OVERVIEW_QUESTION.fullmatch(normalized):
        return "all"
    match = _PAGE_SUMMARY_QUESTION.fullmatch(normalized)
    if match is None:
        return None
    scope = re.sub(r"\s*(?:-|to)\s*", "-", match["scope"], flags=re.IGNORECASE)
    return re.sub(r"\s*,\s*", ",", scope)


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
        and (passage.complete or re.fullmatch(r"[^:\n]{2,80}:\s*\S.{2,}", passage.text))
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
    from app.ai.prepared_pdf import answer_prepared, prepare_pdf, report_prepared

    payload = prepare_pdf(data)
    question = " ".join(question.strip().rstrip("?.").split())
    scope = summary_scope(question)
    if scope is not None:
        return _report_answer(report_prepared(payload, scope, "medium"))
    return answer_prepared(payload, question)


def _report_answer(report: GroundedReport) -> GroundedAnswer:
    if report.findings:
        citations = [citation for item in report.findings[:3] for citation in item.citations]
        body = "\n\n".join(
            f"{item.text}\n[{_page_label(item.citations)}]" for item in report.findings[:3]
        )
    else:
        citations = [citation for section in report.sections for citation in section.citations][:3]
        if not citations:
            return GroundedAnswer(
                answer="I couldn't read enough text to summarize this PDF.", citations=[]
            )
        body = "I found these passages in the PDF:\n\n" + "\n\n".join(
            f"{citation.quote} [Page {citation.page}]" for citation in citations
        )
    coverage = []
    if report.ocr_pages:
        count = len(report.ocr_pages)
        coverage.append(
            f"Text was recognized from {count} scanned {'page' if count == 1 else 'pages'}."
        )
    if report.textless_pages:
        count = len(report.textless_pages)
        coverage.append(f"{count} {'page' if count == 1 else 'pages'} could not be read.")
    return GroundedAnswer(answer="\n\n".join([body, *coverage]), citations=citations)


def _page_label(citations: list[PageQuote]) -> str:
    pages = sorted({citation.page for citation in citations})
    return ("Page " if len(pages) == 1 else "Pages ") + ", ".join(map(str, pages))


def report_pdf(
    data: bytes, scope: str, depth: Literal["short", "medium", "long", "detailed"]
) -> GroundedReport:
    from app.ai.prepared_pdf import prepare_pdf, report_prepared

    # Validate scope before doing embedding or model work.
    with _open_pdf(data) as pdf:
        _page_numbers(scope, len(pdf))
    return report_prepared(prepare_pdf(data), scope, depth)


def _report_passages(
    pdf: fitz.Document, pages: list[int], passages: list[Passage]
) -> list[Passage]:
    by_page: dict[int, list[Passage]] = defaultdict(list)
    for passage in passages:
        by_page[passage.page].append(passage)
    return [item for page in pages for item in summary_passages(pdf[page - 1], by_page[page])]


def report_from_evidence(
    page_count: int,
    pages: list[int],
    textless: list[int],
    citations: list[PageQuote],
    ranked: list[Passage],
    scanned: dict[int, grounded_summary.ScannedPage],
    limit: int,
    table_passages: list[Passage] | None = None,
) -> GroundedReport:
    findings = [
        ReportFinding(
            text=text, citations=[PageQuote(page=row.page, quote=row.text) for row in rows]
        )
        for text, rows in (
            table_overview(table_passages or [], min(3, limit))
            if not grounded_summary.enabled()
            else []
        )
    ]
    if grounded_summary.enabled():
        sources = [item for scanned_page in scanned.values() for item in scanned_page.sources]
        sources.extend(
            grounded_summary.Source(item.page, item.text, item.heading) for item in ranked
        )
        outlines = [item.question_outline for item in scanned.values() if item.question_outline]
        explanations = (
            outlines
            if len(outlines) == len(pages) <= limit
            else grounded_summary.explain(sources, limit)
        )
        for explanation, evidence in explanations:
            findings.append(
                ReportFinding(
                    text=explanation,
                    citations=[PageQuote(page=item.page, quote=item.quote) for item in evidence],
                )
            )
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
    if not findings and scanned:
        known_pages = {citation.page for citation in citations}
        scan_quotes = [
            PageQuote(page=page, quote=item.sources[0].quote)
            for page, item in scanned.items()
            if page not in known_pages
        ][: max(0, limit - len(citations))]
        if scan_quotes:
            sections["Recognized text"] = scan_quotes
    return GroundedReport(
        page_count=page_count,
        pages_reviewed=len(pages),
        textless_pages=[page for page in textless if page not in scanned],
        findings=findings[:limit],
        summary_mode="model-assisted" if grounded_summary.enabled() and findings else "extractive",
        evidence_pages=sorted({p.page for p in ranked} | set(scanned)),
        findings_pages=sorted(
            {citation.page for finding in findings[:limit] for citation in finding.citations}
        ),
        ocr_pages=sorted(scanned),
        sections=[
            ReportSection(title=title, citations=quotes)
            for title, quotes in sections.items()
            if quotes
        ],
    )
