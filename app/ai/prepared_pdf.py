"""Reusable, verified PDF evidence and the local document search index."""

from __future__ import annotations

import base64
import math
import re
import unicodedata
from array import array
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import replace
from typing import Literal

import pymupdf as fitz
from pydantic import BaseModel, Field

from app.ai import grounded, grounded_summary, local_retrieval
from app.ai.embeddings import generate_deterministic_embedding
from app.ai.grounded_layout import Passage, _sentences, verify_passage
from app.ai.grounded_questions import explicit_question_evidence
from app.ai.search_terms import lexical_tokens
from app.ai.section_evidence import carry_headings, context_passages, section_answer
from app.ai.table_evidence import list_from_table
from app.ai.telemetry import timed_stage

ReportDepth = Literal["short", "medium", "long", "detailed"]
_TOKEN = re.compile(r"[^\W_]+")
_VECTOR_DIM = 64


def search_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"(?<=[^\W\d_])[‐‑-]\s+(?=[^\W\d_])", "", text)


class PreparedPdf(BaseModel):
    lexical_version: int = 0
    page_count: int
    passages: list[Passage]
    contexts: list[Passage] = Field(default_factory=list)
    report_passages: list[Passage]
    textless_pages: list[int]
    scans: dict[int, grounded_summary.ScannedPage]
    terms: list[dict[str, int]]
    lexical_terms: list[dict[str, int]] = Field(default_factory=list)
    vectors: list[list[float]] = Field(default_factory=list)
    vectors_b64: str = ""
    vector_dim: int = 0
    embedding_model: str = "local-deterministic-hash-v1"


def _remove_margin_boilerplate(pdf: fitz.Document, passages: list[Passage]) -> list[Passage]:
    """Remove repeated incomplete margin labels, preserving body facts and page citations."""
    appearances: dict[str, set[int]] = defaultdict(set)

    def margin_label(item: Passage) -> str | None:
        height = pdf[item.page - 1].rect.height
        if (
            item.cells
            or item.complete
            or len(item.text) > 140
            or not (item.top < 72 or item.top > height - 72)
        ):
            return None
        return re.sub(r"\d+", "#", item.text.casefold())

    for passage in passages:
        if (label := margin_label(passage)) is not None:
            appearances[label].add(passage.page)
    repeated = {
        label
        for label, pages in appearances.items()
        if len(pages) >= max(3, math.ceil(len(pdf) / 3))
    }
    return [item for item in passages if margin_label(item) not in repeated]


def _semantic_index(contexts: list[Passage]) -> tuple[list[Passage], list[list[float]]]:
    """Split only rejected inputs, keeping every source span and its own vector."""

    def encode(batch: list[Passage], depth: int = 0) -> tuple[list[Passage], list[list[float]]]:
        try:
            vectors = local_retrieval.embed([search_text(f"{p.heading}\n{p.text}") for p in batch])
            return batch, vectors
        except local_retrieval.EmbeddingInputTooLong:
            if depth >= 20:
                raise
            if len(batch) > 1:
                middle = len(batch) // 2
                left, right = batch[:middle], batch[middle:]
            else:
                passage = batch[0]
                if len(passage.text) <= 64:
                    raise  # A model/prefix problem cannot be fixed by endlessly splitting text.
                middle = len(passage.text) // 2
                space = passage.text.rfind(" ", len(passage.text) // 4, middle + 1)
                if space > 0:
                    middle = space
                left = [replace(passage, text=passage.text[:middle])]
                right = [replace(passage, text=passage.text[middle:])]
            left_contexts, left_vectors = encode(left, depth + 1)
            right_contexts, right_vectors = encode(right, depth + 1)
            return left_contexts + right_contexts, left_vectors + right_vectors

    indexed, vectors = [], []
    for start in range(0, len(contexts), 64):
        parts, encoded = encode(contexts[start : start + 64])
        indexed.extend(parts)
        vectors.extend(encoded)
    if vectors and any(len(v) != len(vectors[0]) for v in vectors):
        raise ValueError("The prepared index mixes incompatible vector spaces.")
    return indexed, vectors


def prepare_pdf(data: bytes) -> str:
    """Extract and verify each document version before it becomes queryable."""
    with grounded._open_pdf(data) as pdf:
        pages = list(range(1, len(pdf) + 1))
        with timed_stage("extraction", "prepare_pdf", page_count=len(pages)):
            raw, textless = grounded._read_passages(pdf, pages)
            scans = grounded_summary.scanned_evidence(pdf, textless)
        verified: dict[int, str] = {}
        text_pages: dict[int, object] = {}

        def supported(items: list[Passage]) -> list[Passage]:
            return [item for item in items if verify_passage(pdf, item, verified, text_pages)]

        with timed_stage("verification", "prepare_pdf", passage_count=len(raw)):
            passages = _remove_margin_boilerplate(pdf, supported(raw))
            report_passages = supported(grounded._report_passages(pdf, pages, passages))
            if scans:
                for number, scan in scans.items():
                    passages.extend(
                        Passage(number, item.quote, item.heading) for item in scan.sources
                    )

            passages = carry_headings(passages)
            contexts = supported(context_passages(passages))
        by_page: dict[int, list[Passage]] = defaultdict(list)
        for context in contexts:
            by_page[context.page].append(context)
        contexts.extend(
            p
            for p in passages
            if p.text != p.heading
            and not p.in_example
            and not any(p.text in c.text for c in by_page[p.page])
        )
        with timed_stage("embedding", "prepare_pdf", context_count=len(contexts)):
            vectors = [
                generate_deterministic_embedding(
                    search_text(f"{p.heading}\n{p.text}"), _VECTOR_DIM
                )
                for p in contexts
            ]
        texts = [search_text(f"{item.heading}\n{item.text}") for item in contexts]
        dimension = len(vectors[0]) if vectors else 0
        compact = array("f", (n for vector in vectors for n in vector))
        if __import__("sys").byteorder != "little":
            compact.byteswap()
        return PreparedPdf(
            lexical_version=1,
            page_count=len(pdf),
            passages=passages,
            contexts=contexts,
            report_passages=report_passages,
            textless_pages=textless,
            scans=scans,
            lexical_terms=[dict(Counter(lexical_tokens(search_text(p.text)))) for p in passages],
            terms=[dict(Counter(lexical_tokens(text))) for text in texts],
            vectors_b64=base64.b64encode(compact.tobytes()).decode("ascii"),
            vector_dim=dimension,
            embedding_model="local-deterministic-hash-v1",
        ).model_dump_json()


def iter_vectors(prepared: PreparedPdf) -> Iterator[Sequence[float]]:
    if prepared.vectors_b64:
        data = array("f")
        data.frombytes(base64.b64decode(prepared.vectors_b64, validate=True))
        if __import__("sys").byteorder != "little":
            data.byteswap()
        if not prepared.vector_dim or len(data) % prepared.vector_dim:
            raise ValueError("The prepared vector index is incomplete.")
        for i in range(0, len(data), prepared.vector_dim):
            yield data[i : i + prepared.vector_dim]
    else:
        yield from prepared.vectors


def _find_evidence(prepared: PreparedPdf, question: str) -> list[Passage]:
    """Fuse keyword and deterministic vector rankings within the supplied document."""
    words = set(lexical_tokens(search_text(question))) - {
        "how",
        "when",
        "can",
        "get",
        "for",
        "from",
        "with",
        "often",
        "paper",
    }
    contexts = prepared.contexts or prepared.passages
    stored_vectors = list(iter_vectors(prepared))
    if not stored_vectors:
        stored_vectors = [
            generate_deterministic_embedding(search_text(f"{p.heading}\n{p.text}"), _VECTOR_DIM)
            for p in contexts
        ]
    vector_dim = len(stored_vectors[0]) if stored_vectors else _VECTOR_DIM
    vector = generate_deterministic_embedding(question, vector_dim)
    if prepared.lexical_version != 1:
        prepared.terms = [
            dict(Counter(lexical_tokens(search_text(p.text))))
            for p in (prepared.contexts or prepared.passages)
        ]
        prepared.lexical_terms = [
            dict(Counter(lexical_tokens(search_text(p.text)))) for p in prepared.passages
        ]
    count = len(prepared.terms)
    # BM25 reduces the influence of common words and long boilerplate paragraphs.
    lengths = [sum(t.values()) for t in prepared.terms]
    average = sum(lengths) / max(1, count)
    idf = {
        word: math.log(
            1
            + (count - sum(word in t for t in prepared.terms) + 0.5)
            / (sum(word in t for t in prepared.terms) + 0.5)
        )
        for word in words
    }

    def lexical(i: int) -> float:
        return sum(
            idf[word]
            * prepared.terms[i].get(word, 0)
            * 2.2
            / (prepared.terms[i].get(word, 0) + 1.2 * (0.25 + 0.75 * lengths[i] / max(1, average)))
            for word in words
        )

    keyword = sorted(range(count), key=lexical, reverse=True)
    similarities = [sum(a * b for a, b in zip(vector, v, strict=True)) for v in stored_vectors]
    dense = sorted(range(len(similarities)), key=similarities.__getitem__, reverse=True)
    scores: dict[int, float] = defaultdict(float)
    for ranking in (keyword[:20], dense[:20]):
        for rank, index in enumerate(ranking, 1):
            scores[index] += 1 / (60 + rank)
    contextual = [
        contexts[index]
        for index in sorted(scores, key=scores.__getitem__, reverse=True)
        if words and any(word in prepared.terms[index] for word in words) and lexical(index) > 0
    ][:12]  # Bound parent context before selecting complete source sentences.
    # Lexical sentence retrieval complements paragraph embeddings. A long abstract
    # can dilute a short list of dataset names or an isolated event/date field.
    sentence_terms = prepared.lexical_terms or [
        dict(Counter(lexical_tokens(search_text(p.text)))) for p in prepared.passages
    ]
    total = len(sentence_terms)
    weights = {
        word: math.log(
            1
            + (total - sum(word in t for t in sentence_terms) + 0.5)
            / (sum(word in t for t in sentence_terms) + 0.5)
        )
        for word in words
    }

    def sentence_score(i: int) -> float:
        # Rare answer-bearing terms must not lose to generic verbs just because
        # their concise sentence repeats fewer of the question's words.
        if not words:
            return 0
        return sum(weights[word] for word in words if word in sentence_terms[i]) / (
            1 + sum(sentence_terms[i].values()) / 100
        )

    best = sorted(range(total), key=sentence_score, reverse=True)
    direct = [
        prepared.passages[i]
        for i in best[:8]
        if sentence_score(i) >= 1
        and prepared.passages[i].text != prepared.passages[i].heading
        and not prepared.passages[i].in_example
    ]
    count_question = bool(re.search(r"\b(?:how many|number of)\b", question, re.I))
    scopes = [
        set(lexical_tokens(x))
        for x in re.findall(r"\b(?:all|every|each)\s+([\w-]+)", question, re.I)
    ]

    def scoped(p: Passage) -> bool:
        return (
            bool(scopes)
            and bool(re.search(r"\b(?:all|every|each)\b", p.text, re.I))
            and all(w <= set(lexical_tokens(p.text)) for w in scopes)
        )

    counted = [
        p
        for p in prepared.passages
        if count_question
        and local_retrieval._has_requested_count(question, p.text)
        and not p.in_example
        and p.text != p.heading
    ]
    counted.sort(
        key=lambda p: (
            scoped(p),
            sum(weights.get(w, 0) for w in set(lexical_tokens(p.text)))
            / (1 + len(p.text.split()) / 100),
        ),
        reverse=True,
    )
    preferred = {(p.page, p.text) for p in counted[:6] if not scopes or scoped(p)}
    combined = []
    seen = set()
    for p in counted[:6] + direct + contextual:
        key = (p.page, p.text)
        if key not in seen:
            combined.append(p)
            seen.add(key)
    windows = []
    keys = set()
    for parent in combined:
        for text in [parent.text] if parent.cells else _sentences(parent.text):
            text = text.strip()
            key = (parent.page, text)
            if text and key not in keys and text != parent.heading:
                windows.append(replace(parent, text=text))
                keys.add(key)
    scoped_windows = [p for p in windows if (p.page, p.text) in preferred]
    if count_question and scopes and scoped_windows:
        windows = scoped_windows
    windows.sort(
        key=lambda p: (
            (p.page, p.text) in preferred,
            sum(weights.get(w, 0) for w in set(lexical_tokens(p.text)))
            / (1 + len(p.text.split()) / 100),
        ),
        reverse=True,
    )
    return windows[:12]


def find_evidence(prepared: PreparedPdf, question: str) -> list[Passage]:
    """Return ranked evidence and emit content-free retrieval timing."""
    with timed_stage(
        "retrieval",
        "find_evidence",
        context_count=len(prepared.contexts or prepared.passages),
    ):
        return _find_evidence(prepared, question)


def _full_answer_requested(question: str) -> bool:
    return bool(
        re.search(
            r"\b(?:list|what are|which are|full section|entire section|complete section)\b|\b(?:show|give|name)\b.*\ball\b",
            question,
            re.I,
        )
    )


def _checked_answer(
    question: str, text: str, sources: list[Passage], prepared: PreparedPdf
) -> grounded.GroundedAnswer | None:
    with timed_stage("verification", "answer", source_count=len(sources)):
        return _checked_answer_without_telemetry(question, text, sources, prepared)


def _checked_answer_without_telemetry(
    question: str, text: str, sources: list[Passage], prepared: PreparedPdf
) -> grounded.GroundedAnswer | None:
    if (
        not sources
        or not text.strip()
        or (not _full_answer_requested(question) and len(text.split()) > 80)
    ):
        return None  # Reject overlong responses; never cut away a qualification.
    citations = []
    seen = set()
    for source in sources:
        if source.in_example or not local_retrieval.answer_shape_valid(question, source):
            return None
        if not any(
            p.page == source.page and local_retrieval.source_span(source.text, p.text) is not None
            for p in prepared.passages + prepared.contexts
        ):
            return None
        if (source.page, source.text) not in seen:
            citations.append(grounded.PageQuote(page=source.page, quote=source.text))
            seen.add((source.page, source.text))
    return grounded.GroundedAnswer(answer=text, citations=citations)


def _relationship_evidence(question: str, passages: list[Passage]) -> list[Passage]:
    match = re.fullmatch(
        r"what (?:does|do) (.+?) (?:show|prove|demonstrate|confirm|establish|mean)", question, re.I
    )
    if not match:
        return []
    relation = re.compile(
        rf"^(?:the\s+)?{re.escape(match[1].strip())}\s+(?:shows?|proves?|demonstrates?|confirms?|establish(?:es)?|means?)\s+.+",
        re.I,
    )
    matches = [p for p in passages if p.complete and not p.in_example and relation.match(p.text)]
    return matches[:1] if len({p.text.casefold() for p in matches}) == 1 else []


def answer_prepared(payload: str, question: str) -> grounded.GroundedAnswer:
    prepared = PreparedPdf.model_validate_json(payload)
    question = " ".join(question.strip().rstrip("?.").split())
    with timed_stage("retrieval", "answer", passage_count=len(prepared.passages)):
        section = section_answer(question, prepared.passages)
    if section and _full_answer_requested(question):
        checked = _checked_answer(question, section[0], section[1], prepared)
        if checked:
            with timed_stage("generation", "answer", result_count=1):
                return checked
    with timed_stage("retrieval", "answer", passage_count=len(prepared.passages)):
        listed = list_from_table(question, prepared.passages)
    if listed:
        checked = _checked_answer(question, listed[0], listed[1], prepared)
        if checked:
            with timed_stage("generation", "answer", result_count=1):
                return checked
    with timed_stage("retrieval", "answer", passage_count=len(prepared.passages)):
        supported = (
            _relationship_evidence(question, prepared.passages)
            or explicit_question_evidence(question, prepared.passages)
            or grounded._fact_evidence(question, prepared.passages)
        )
    if supported:
        checked = _checked_answer(question, supported[0].text, supported[:1], prepared)
        if checked:
            with timed_stage("generation", "answer", result_count=1):
                return checked
    with timed_stage("generation", "answer", result_count=0):
        return grounded.GroundedAnswer(answer=grounded.CANNOT_ANSWER, citations=[])


def report_prepared(payload: str, scope: str, depth: ReportDepth) -> grounded.GroundedReport:
    prepared = PreparedPdf.model_validate_json(payload)
    pages = grounded._page_numbers(scope, prepared.page_count)
    page_set = set(pages)
    limit = grounded._BUDGETS[depth]
    with timed_stage("retrieval", "summary", page_count=len(pages)):
        candidates = grounded._report_candidates(
            [p for p in prepared.passages if p.page in page_set and p.page not in prepared.scans],
            pages,
            limit,
        )
        ranked = grounded_summary.ranked_passages(
            [p for p in prepared.report_passages if p.page in page_set], pages=len(pages)
        )
    with timed_stage(
        "generation",
        "summary",
        source_count=len(candidates[:limit]) + len(ranked),
    ):
        return grounded.report_from_evidence(
            prepared.page_count,
            pages,
            [number for number in prepared.textless_pages if number in page_set],
            [grounded.PageQuote(page=p.page, quote=p.text) for p in candidates[:limit]],
            ranked,
            {number: item for number, item in prepared.scans.items() if number in page_set},
            limit,
            [p for p in prepared.passages if p.page in page_set],
        )
