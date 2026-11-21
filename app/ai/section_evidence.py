"""Document-independent section context, including lists continued across pages."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace

from app.ai.grounded_layout import Passage

_WORD = re.compile(r"[^\W\d_]+")
_STOP = set(
    "what which who is are was were the a an all list name please give me show tell about in this document pdf listed say says does do it of and explain describe".split()
)
_BULLET = re.compile(r"^[\s\u200b]*(?:[•●✓\u0013\u0017\-]|\d+[.)])\s*[\u200b]*\s*")


def terms(text: str) -> set[str]:
    return {
        w[:-1] if len(w) > 4 and w.endswith("s") else w
        for w in _WORD.findall(text.casefold())
        if w not in _STOP
    }


def carry_headings(passages: Sequence[Passage]) -> list[Passage]:
    """Continue the last section across page boundaries until a new heading occurs."""
    current = ""
    size = 0.0
    result = []
    for p in passages:
        if p.heading:
            current, size = p.heading, p.heading_size
        elif current and not p.cells:
            p = replace(p, heading=current, heading_size=size)
        result.append(p)
    return result


def section_answer(question: str, passages: Sequence[Passage]) -> tuple[str, list[Passage]] | None:
    """Answer a named section request with its body, never with just its heading."""
    focus = terms(question)
    if not focus:
        return None
    headings = [
        (i, p)
        for i, p in enumerate(passages)
        if p.heading and p.text == p.heading and not p.in_example
    ]
    matches = [(i, p) for i, p in headings if terms(p.heading) == focus]
    # Ambiguous repeated headings must not silently choose a different section.
    if len(matches) != 1:
        return None
    start, title = matches[0]
    end = len(passages)
    for i, p in headings:
        if i > start and (not title.heading_size or p.heading_size >= title.heading_size - 0.1):
            end = i
            break
    body = [
        p
        for p in passages[start + 1 : end]
        if not p.in_example and not p.cells and p.text != p.heading
    ]
    if not body:
        return None
    if sum(len(p.text) for p in body) > 12_000:
        return None  # Long sections use the ranked context route instead.
    paragraphs: list[str] = []
    for p in body:
        raw = p.text.replace("\u200b", "").strip()
        bullet = _BULLET.match(raw)
        value = _BULLET.sub("", raw) if bullet else raw
        if paragraphs and not bullet and not paragraphs[-1].endswith((".", "?", "!", ":", ";")):
            paragraphs[-1] += " " + value
        else:
            paragraphs.append(("• " if bullet else "") + value)
    return "\n".join(paragraphs), body


def context_passages(passages: Sequence[Passage], budget: int = 1800) -> list[Passage]:
    """Join fragments from the same page/section before indexing; retain exact source text."""
    groups: list[Passage] = []
    for p in carry_headings(passages):
        if p.text == p.heading or p.in_example:
            continue
        if (
            groups
            and bool(p.cells) == bool(groups[-1].cells)
            and (not p.cells or {c.header for c in p.cells} == {c.header for c in groups[-1].cells})
            and p.page == groups[-1].page
            and p.heading == groups[-1].heading
            and len(groups[-1].text) + len(p.text) + 1 <= budget
        ):
            groups[-1] = replace(
                groups[-1], text=groups[-1].text + " " + p.text, cells=groups[-1].cells + p.cells
            )
        else:
            groups.append(p)
    bounded = []
    for p in groups:
        text = p.text
        while len(text) > budget:
            end = text.rfind(" ", 0, budget)
            end = end if end > 0 else budget
            bounded.append(replace(p, text=text[:end]))
            text = text[end:].strip()
        if text:
            bounded.append(replace(p, text=text))
    return bounded
