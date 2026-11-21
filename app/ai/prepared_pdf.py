"""Reusable, verified PDF evidence and the local document search index."""

from __future__ import annotations

import base64
import math
import os
import re
import unicodedata
from array import array
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from typing import Literal

from pydantic import BaseModel, Field

from app.ai import grounded, grounded_summary, local_retrieval
from app.ai.embeddings import generate_deterministic_embedding
from app.ai.grounded_layout import Passage, verify_passage
from app.ai.grounded_questions import explicit_question_evidence
from app.ai.section_evidence import carry_headings, context_passages, section_answer
from app.ai.section_evidence import terms as query_terms
from app.ai.table_evidence import list_from_table

ReportDepth = Literal["short", "medium", "long", "detailed"]
_TOKEN = re.compile(r"[^\W_]+")
_VECTOR_DIM = 64


def search_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"(?<=[^\W\d_])[‐‑-]\s+(?=[^\W\d_])", "", text)


class PreparedPdf(BaseModel):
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


def prepare_pdf(data: bytes) -> str:
    """Extract and verify each document version before it becomes queryable."""
    with grounded._open_pdf(data) as pdf:
        pages = list(range(1, len(pdf) + 1))
        raw, textless = grounded._read_passages(pdf, pages)
        verified: dict[int, str] = {}
        text_pages: dict[int, object] = {}

        def supported(items: list[Passage]) -> list[Passage]:
            return [item for item in items if verify_passage(pdf, item, verified, text_pages)]

        passages = supported(raw)
        report_passages = []
        scans = {}
        report_passages = supported(grounded._report_passages(pdf, pages, passages))
        scans = grounded_summary.scanned_evidence(pdf, textless)
        if scans:
            for number, scan in scans.items():
                passages.extend(Passage(number, item.quote, item.heading) for item in scan.sources)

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
        texts = [search_text(f"{item.heading}\n{item.text}") for item in contexts]
        vectors = (
            local_retrieval.embed(texts)
            if grounded_summary.enabled()
            else [generate_deterministic_embedding(text, _VECTOR_DIM) for text in texts]
        )
        dimension = len(vectors[0]) if vectors else 0
        compact = array("f", (n for vector in vectors for n in vector))
        if __import__("sys").byteorder != "little":
            compact.byteswap()
        return PreparedPdf(
            page_count=len(pdf),
            passages=passages,
            contexts=contexts,
            report_passages=report_passages,
            textless_pages=textless,
            scans=scans,
            lexical_terms=[dict(Counter(query_terms(search_text(p.text)))) for p in passages],
            terms=[
                dict(
                    Counter(
                        word[:-1] if len(word) > 4 and word.endswith("s") else word
                        for word in _TOKEN.findall(text.casefold())
                    )
                )
                for text in texts
            ],
            vectors_b64=base64.b64encode(compact.tobytes()).decode("ascii"),
            vector_dim=dimension,
            embedding_model=local_retrieval.EMBED_MODEL
            if grounded_summary.enabled()
            else "local-deterministic-hash-v1",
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


def find_evidence(prepared: PreparedPdf, question: str) -> list[Passage]:
    """Fuse keyword and deterministic vector rankings within the supplied document."""
    words = query_terms(search_text(question)) - {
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
    vector = (
        local_retrieval.embed([question], query=True)[0]
        if prepared.embedding_model == local_retrieval.EMBED_MODEL
        else generate_deterministic_embedding(question, _VECTOR_DIM)
    )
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
    similarities = [
        sum(a * b for a, b in zip(vector, v, strict=True)) for v in iter_vectors(prepared)
    ]
    dense = sorted(range(len(similarities)), key=similarities.__getitem__, reverse=True)
    scores: dict[int, float] = defaultdict(float)
    for ranking in (keyword[:20], dense[:20]):
        for rank, index in enumerate(ranking, 1):
            scores[index] += 1 / (60 + rank)
    contextual = [
        (prepared.contexts or prepared.passages)[index]
        for index in sorted(scores, key=scores.__getitem__, reverse=True)
        if prepared.embedding_model != local_retrieval.EMBED_MODEL
        or similarities[index] >= float(os.getenv("DOCUMENT_RETRIEVAL_MIN_COSINE", "0.60"))
        or (
            words
            and sum(word in prepared.terms[index] for word in words) >= max(1, len(words) * 0.6)
            and lexical(index) >= 1.0
        )
    ][:6]  # Bound model context after filtering irrelevant semantic neighbours.
    # Lexical sentence retrieval complements paragraph embeddings. A long abstract
    # can dilute a short list of dataset names or an isolated event/date field.
    sentence_terms = prepared.lexical_terms or [
        dict(Counter(query_terms(search_text(p.text)))) for p in prepared.passages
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
        hits = sum(word in sentence_terms[i] for word in words)
        if not words or hits < max(1, len(words) * 0.6):
            return 0
        return sum(weights[word] for word in words if word in sentence_terms[i]) / (
            1 + sum(sentence_terms[i].values()) / 100
        )

    best = sorted(range(total), key=sentence_score, reverse=True)
    direct = [
        prepared.passages[i]
        for i in best[:3]
        if sentence_score(i) >= 1
        and prepared.passages[i].text != prepared.passages[i].heading
        and not prepared.passages[i].in_example
    ]
    combined = []
    seen = set()
    for p in direct + contextual:
        key = (p.page, p.text)
        if key not in seen:
            combined.append(p)
            seen.add(key)
    return combined[:6]


def answer_prepared(payload: str, question: str) -> grounded.GroundedAnswer:
    prepared = PreparedPdf.model_validate_json(payload)
    question = " ".join(question.strip().rstrip("?.").split())
    section = section_answer(question, prepared.passages)
    if section:
        text, sources = section
        return grounded.GroundedAnswer(
            answer=text, citations=[grounded.PageQuote(page=p.page, quote=p.text) for p in sources]
        )
    listed = list_from_table(question, prepared.passages)
    if listed:
        text, rows = listed
        return grounded.GroundedAnswer(
            answer=text,
            citations=[grounded.PageQuote(page=row.page, quote=row.text) for row in rows],
        )
    # Check the whole document for conflicts before accepting a ranked match.
    supported = explicit_question_evidence(question, prepared.passages) or grounded._fact_evidence(
        question, prepared.passages
    )
    if supported:
        match = supported[0]
        if len(match.text) <= grounded.MAX_QUOTE_CHARS:
            return grounded.GroundedAnswer(
                answer=match.text,
                citations=[grounded.PageQuote(page=match.page, quote=match.text)],
            )
    if prepared.embedding_model == local_retrieval.EMBED_MODEL:
        candidates = [item for item in find_evidence(prepared, question) if not item.in_example]
        selected = local_retrieval.select_answers(question, candidates)
        if selected:
            return grounded.GroundedAnswer(
                answer="\n\n".join(item.text for item in selected),
                citations=[
                    grounded.PageQuote(page=item.page, quote=item.text) for item in selected
                ],
            )
    return grounded.GroundedAnswer(answer=grounded.CANNOT_ANSWER, citations=[])


def report_prepared(payload: str, scope: str, depth: ReportDepth) -> grounded.GroundedReport:
    prepared = PreparedPdf.model_validate_json(payload)
    pages = grounded._page_numbers(scope, prepared.page_count)
    page_set = set(pages)
    limit = grounded._BUDGETS[depth]
    candidates = grounded._report_candidates(
        [p for p in prepared.passages if p.page in page_set and p.page not in prepared.scans],
        pages,
        limit,
    )
    ranked = grounded_summary.ranked_passages(
        [p for p in prepared.report_passages if p.page in page_set], pages=len(pages)
    )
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
