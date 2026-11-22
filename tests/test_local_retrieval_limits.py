"""Limit redundant generated quotations without removing verification."""

import json

import httpx
import pytest

from app.ai import local_retrieval
from app.ai.grounded_layout import Passage


@pytest.mark.parametrize(
    ("question", "limit"), [("When does cargo leave?", 1), ("List all departure days.", 3)]
)
def test_quote_limit_matches_existing_answer_cardinality(monkeypatch, question, limit):
    recorded = []
    quote = "Cargo leaves on Tuesday."

    def respond(request):
        body = json.loads(request.content)
        recorded.append(body)
        reply = {"answers": [{"id": 0, "quote": quote}]} if len(recorded) == 1 else {"ids": [0]}
        return httpx.Response(200, json={"message": {"content": json.dumps(reply)}})

    real_client = httpx.Client
    monkeypatch.setattr(
        local_retrieval.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    assert local_retrieval.select_answers(question, [Passage(1, quote)])[0].text == quote
    assert recorded[0]["format"]["properties"]["answers"]["maxItems"] == limit
    assert len(recorded) == 2
