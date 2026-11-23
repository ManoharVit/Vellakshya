"""Limit deterministic extractive answers to the requested cardinality."""

import pytest

from app.ai import local_retrieval
from app.ai.grounded_layout import Passage


@pytest.mark.parametrize(
    ("question", "limit"), [("When does cargo leave?", 1), ("List all departure days.", 3)]
)
def test_quote_limit_matches_existing_answer_cardinality(question, limit):
    passages = [
        Passage(1, "Cargo leaves on Tuesday; the departure day is Tuesday."),
        Passage(2, "Cargo leaves on Wednesday; the departure day is Wednesday."),
        Passage(3, "Cargo leaves on Thursday; the departure day is Thursday."),
        Passage(4, "The warehouse opens on Friday."),
    ]
    result = local_retrieval.select_answers(question, passages)
    assert len(result) == limit
    assert all("Cargo leaves" in item.text for item in result)
