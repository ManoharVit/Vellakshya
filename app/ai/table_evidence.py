"""Answer table-list questions and summarize tables using verified cells."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence

from app.ai.grounded_layout import Passage

_WORD = re.compile(r"[^\W\d_]+")
_LIST = re.compile(
    r"^(?:what|which) (?:are|were) (?:the )?|^(?:please )?(?:list|name|give me|show me) (?:the |all )?",
    re.I,
)
_COUNT = re.compile(r"\b(\d{1,3})\b")
_ORDINAL = re.compile(r"(?:#|no\.?|number|index|id|s\.?no\.?)", re.I)
_STOP = {
    "a",
    "an",
    "the",
    "all",
    "are",
    "were",
    "what",
    "which",
    "of",
    "in",
    "this",
    "document",
    "pdf",
    "listed",
    "foundational",
    "list",
    "name",
    "please",
    "me",
    "give",
    "show",
}


def terms(value: str) -> set[str]:
    return {
        word[:-1] if len(word) > 3 and word.endswith("s") else word
        for word in _WORD.findall(value.casefold())
        if word not in _STOP
    }


def tables(passages: Sequence[Passage]) -> list[list[Passage]]:
    groups: dict[tuple, list[Passage]] = defaultdict(list)
    for passage in passages:
        if passage.cells:
            # Header coordinates keep distinct tables with identical columns apart.
            key = (passage.page, tuple((c.header, c.header_rect) for c in passage.cells))
            groups[key].append(passage)
    return list(groups.values())


def list_from_table(question: str, passages: Sequence[Passage]) -> tuple[str, list[Passage]] | None:
    if not _LIST.match(question):
        return None
    focus = terms(_LIST.sub("", question))
    if not focus:
        return None
    count = _COUNT.search(question)
    candidates = []
    for rows in tables(passages):
        if count and int(count[1]) != len(rows):
            continue
        for column, cell in enumerate(rows[0].cells):
            header_terms = terms(cell.header)
            if not header_terms or not header_terms <= focus:
                continue
            values = [row.cells[column].text for row in rows]
            if len(set(values)) != len(values) or len(values) > 30:
                continue
            candidates.append((len(header_terms), values, rows))
    if not candidates:
        return None
    candidates.sort(key=lambda candidate: candidate[0], reverse=True)
    best = candidates[0]
    if any(score == best[0] and values != best[1] for score, values, _ in candidates[1:]):
        return None
    return "\n".join(f"{i}. {value}" for i, value in enumerate(best[1], 1)), best[2]


def table_overview(passages: Sequence[Passage], limit: int) -> list[tuple[str, list[Passage]]]:
    results = []
    grouped = tables(passages)
    numbered = [
        rows
        for rows in grouped
        if any(_ORDINAL.fullmatch(c.header.strip()) for c in rows[0].cells) and len(rows) >= 3
    ]
    if numbered:
        first = numbered[0]
        grouped = [
            first,
            *(rows for rows in grouped if rows is not first and rows[0].page >= first[0].page),
        ]
    for rows in grouped:
        if len(rows) < 3 or len(rows) > 15:
            continue
        columns = [
            i for i, cell in enumerate(rows[0].cells) if not _ORDINAL.fullmatch(cell.header.strip())
        ]
        if not columns:
            continue
        column = columns[0]
        values = [row.cells[column].text for row in rows]
        if len(set(values)) != len(values) or sum(len(value.split()) for value in values) > 85:
            continue
        label = rows[0].cells[column].header
        text = f"{label.capitalize()}: " + "; ".join(values) + "."
        results.append((text, rows))
        if len(results) == limit:
            break
    return results
