"""Portable ingestion checks independent of evaluation PDFs or fixed questions."""

import pymupdf
import pytest

from app.ai import local_retrieval
from app.ai.grounded_layout import Passage
from app.ai.prepared_pdf import _remove_margin_boilerplate, _semantic_index


def test_model_rejected_input_is_split_without_losing_text_or_source_metadata(monkeypatch):
    source = Passage(7, ("alpha..beta " * 70) + "TAIL_SENTINEL", "Table of Contents", top=87)
    short = Passage(8, "A short unrelated source.")
    calls = []

    def embed(texts, **kwargs):
        calls.extend(texts)
        if any(len(text) > 210 for text in texts):
            raise local_retrieval.EmbeddingInputTooLong("context length")
        return [[float(len(text)), 1.0] for text in texts]

    monkeypatch.setattr(local_retrieval, "embed", embed)
    contexts, vectors = _semantic_index([source, short])
    parts = [c for c in contexts if c.page == 7]
    assert "".join(c.text for c in parts) == source.text
    assert all(c.heading == source.heading and c.top == source.top for c in parts)
    assert contexts[-1] == short
    assert len(contexts) == len(vectors)
    assert all(
        v == [float(len(f"{c.heading}\n{c.text}")), 1.0]
        for c, v in zip(contexts, vectors, strict=True)
    )


def test_non_context_errors_are_not_retried_or_hidden(monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("invalid model response")

    monkeypatch.setattr(local_retrieval, "embed", broken)
    with pytest.raises(ValueError, match="invalid model response"):
        _semantic_index([Passage(1, "An otherwise valid source.")])


def test_repeated_margin_labels_removed_but_body_facts_and_cover_title_retained():
    with pymupdf.open() as pdf:
        passages = []
        for page in range(1, 5):
            pdf.new_page()
            passages += [
                Passage(page, "ORION REVIEW 22-5", top=30),
                Passage(page, f"Page {page}", top=815),
                Passage(page, "The approved limit is 23 credits.", top=150),
            ]
        title = Passage(1, "Independent review handbook", top=200)
        passages.append(title)
        kept = _remove_margin_boilerplate(pdf, passages)
        assert title in kept
        assert [c.text for c in kept if c.text != title.text] == [
            "The approved limit is 23 credits."
        ] * 4
