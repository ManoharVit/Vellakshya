"""Release blockers isolated from broad suites; no external services or user PDFs."""

import json

import httpx
import pymupdf
import pytest

from app.ai import grounded_summary, local_retrieval
from app.ai.grounded_layout import Passage, page_passages
from app.ai.prepared_pdf import PreparedPdf, prepare_pdf

MODEL_RUNTIME_REMOVED = pytest.mark.skip(
    reason="Model-provider protocol was removed by the no-AI product policy."
)


def use_model_transport(monkeypatch, respond):
    client = httpx.Client
    monkeypatch.setattr(
        local_retrieval.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )


def test_visible_lines_survive_a_partial_cover_on_one_shared_text_span():
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text(
            (72, 90),
            "Visible opening should remain.\nCovered line must be excluded.\nVisible closing should remain.",
            fontsize=11,
        )
        page.draw_rect((65, 97, 400, 110), color=None, fill=(1, 1, 1))
        assert "Visible opening" in page.get_text()
        quotes = " ".join(p.text for p in page_passages(page))
        assert "Visible opening should remain." in quotes
        assert "Visible closing should remain." in quotes
        assert "Covered line must be excluded." not in quotes


@MODEL_RUNTIME_REMOVED
def test_prepare_splits_model_rejected_inputs_without_losing_tail_evidence(monkeypatch):
    requests = []

    def respond(request):
        body = json.loads(request.content)
        inputs = body["input"]
        assert body["truncate"] is False
        requests.extend(inputs)
        if any(len(s) > 250 for s in inputs):
            return httpx.Response(
                400, json={"error": "the input length exceeds the context length"}
            )
        return httpx.Response(200, json={"embeddings": [[1.0, 0.0] for _ in inputs]})

    use_model_transport(monkeypatch, respond)
    monkeypatch.setattr(grounded_summary, "enabled", lambda: True)
    content = "The archive contains registered control records for every inspected component. " * 8
    content += "The final control record is COBALT-28."
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        assert page.insert_textbox((50, 72, 550, 700), content, fontsize=10) >= 0
        payload = pdf.tobytes()
    prepared = PreparedPdf.model_validate_json(prepare_pdf(payload))
    assert any("COBALT-28" in p.text for p in prepared.contexts)
    assert any(len(s) > 250 for s in requests)  # The test exercised overflow handling.
    assert prepared.vector_dim > 0
    assert len(prepared.terms) == len(prepared.contexts)


@MODEL_RUNTIME_REMOVED
def test_exact_short_facts_reach_summary_verification(monkeypatch):
    source = grounded_summary.Source(1, "Logs must be retained for 23 months.")
    called = []

    def generate(client, instructions, content, schema, *, tokens):
        called.append(schema.__name__)
        if schema is grounded_summary.Draft:
            return schema(findings=[{"text": source.quote, "source_ids": [0]}])
        return schema(supported_finding_ids=[0])

    monkeypatch.setattr(grounded_summary, "_generate", generate)
    result = grounded_summary._explain(None, [source], 6)
    assert result == [(source.quote, [source])]
    assert called == ["Draft", "Verification"]


@pytest.mark.parametrize(
    ("question", "quote"),
    [
        ("Is the policy optional or mandatory?", "ORION 200-4 MODEL 1.0"),
        (
            "How many inspection processes apply to all projects?",
            "The plan applies to inspection projects under standard NPR 7123.1.",
        ),
    ],
    ids=["header-is-not-an-answer", "standard-identifier-is-not-a-count"],
)
@MODEL_RUNTIME_REMOVED
def test_source_binding_alone_does_not_establish_answer_relevance(monkeypatch, question, quote):
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        output = {"answers": [{"id": 0, "quote": quote}]} if len(calls) == 1 else {"ids": [0]}
        return httpx.Response(200, json={"message": {"content": json.dumps(output)}})

    use_model_transport(monkeypatch, respond)
    source = Passage(1, quote + " Additional document context.")
    assert quote in source.text  # Both bad answers are literal source spans.
    result = local_retrieval.select_answers(question, [source])
    assert result == []
    assert len(calls) == 2  # Selection and verifier both approved the injected bad span.


@MODEL_RUNTIME_REMOVED
def test_null_embedding_payload_is_a_validation_error(monkeypatch):
    use_model_transport(monkeypatch, lambda request: httpx.Response(200, json={"embeddings": None}))
    with pytest.raises(ValueError, match="incomplete|invalid"):
        local_retrieval.embed(["A valid source sentence."])


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"embeddings": None},
        {"embeddings": []},
        {"embeddings": [None]},
        {"embeddings": ["wrong"]},
        {"embeddings": [[]]},
        {"embeddings": [[True, 1]]},
        {"embeddings": [["1", 2]]},
        {"embeddings": [[0, 0]]},
        {"embeddings": [[1], [2]]},
    ],
)
@MODEL_RUNTIME_REMOVED
def test_invalid_embedding_responses_fail_explicitly(monkeypatch, payload):
    use_model_transport(monkeypatch, lambda request: httpx.Response(200, json=payload))
    with pytest.raises(ValueError, match="invalid|incomplete|incompatible"):
        local_retrieval.embed(["One source fact."])


@pytest.mark.parametrize(
    "body",
    [
        '{"embeddings":[[NaN,1]]}',
        '{"embeddings":[[Infinity,1]]}',
        '{"embeddings":[[1e309,1]]}',
        '{"embeddings":[[1e308,1e308,1e308,1e308]]}',
    ],
)
@MODEL_RUNTIME_REMOVED
def test_nonfinite_or_overflowing_embeddings_fail_explicitly(monkeypatch, body):
    use_model_transport(monkeypatch, lambda request: httpx.Response(200, text=body))
    with pytest.raises(ValueError, match="invalid|incompatible"):
        local_retrieval.embed(["One source fact."])


@MODEL_RUNTIME_REMOVED
def test_normalization_and_dimensions_apply_across_batches(monkeypatch):
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        return httpx.Response(200, json={"embeddings": [[3, 4] for _ in body["input"]]})

    use_model_transport(monkeypatch, respond)
    assert local_retrieval.embed(["source"] * 65) == [[0.6, 0.8]] * 65
    assert len(calls) == 2
    assert all(c["truncate"] is False for c in calls)


@MODEL_RUNTIME_REMOVED
def test_dimension_changes_across_batches_fail_explicitly(monkeypatch):
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        return httpx.Response(
            200,
            json={
                "embeddings": [([1, 2] if len(calls) == 1 else [1, 2, 3]) for _ in body["input"]]
            },
        )

    use_model_transport(monkeypatch, respond)
    with pytest.raises(ValueError, match="incompatible"):
        local_retrieval.embed(["source"] * 65)


@MODEL_RUNTIME_REMOVED
def test_empty_embedding_request_does_not_call_provider(monkeypatch):
    def unexpected(request):
        pytest.fail("Empty input must not call the provider")

    use_model_transport(monkeypatch, unexpected)
    assert local_retrieval.embed([]) == []


@pytest.mark.parametrize("status", [400, 401, 429, 503])
@MODEL_RUNTIME_REMOVED
def test_non_overflow_http_errors_are_not_retried_as_context_failures(monkeypatch, status):
    from app.ai.prepared_pdf import _semantic_index

    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(status, json={"error": "Provider failure unrelated to context size"})

    use_model_transport(monkeypatch, respond)
    with pytest.raises(httpx.HTTPStatusError):
        _semantic_index([Passage(1, "A valid source fact." * 20)])
    assert len(calls) == 1


@pytest.mark.parametrize(
    "question,quote,accepted",
    [
        (
            "How many inspection processes apply to all projects?",
            "All 17 inspection processes apply to all projects.",
            True,
        ),
        (
            "How many inspection processes apply to all projects?",
            "Seventeen inspection processes apply to all projects.",
            True,
        ),
        (
            "How many inspection processes apply to all projects?",
            "The number of inspection processes is 17.",
            True,
        ),
        ("How many inspection processes apply to all projects?", "Inspection processes: 17", True),
        (
            "How many inspection processes apply to all projects?",
            "Inspection processes were revised in 2025.",
            False,
        ),
        (
            "How many inspection processes apply to all projects?",
            "Inspection processes follow standard ISO 9001.",
            False,
        ),
        (
            "How many inspection processes apply to all projects?",
            "Inspection processes refer to RFC 9110.",
            False,
        ),
        (
            "How many inspection processes apply to all projects?",
            "Inspection processes use model 4.1.",
            False,
        ),
        (
            "How many inspection processes apply to all projects?",
            "Inspection processes changed on 2025-01-03.",
            False,
        ),
        ("How many GPUs are used?", "The system uses 8 GPUs.", True),
        (
            "How many identical layers make up the encoder?",
            "The encoder contains N=6 identical layers.",
            True,
        ),
        ("What is the document title?", "ORION 200-4 MODEL 1.0", True),
        ("What is the policy?", "ORION 200-4 MODEL 1.0", False),
        ("When does cargo leave?", "Cargo leaves on Tuesday.", True),
    ],
)
@MODEL_RUNTIME_REMOVED
def test_answer_shape_checks_keep_genuine_answers_and_reject_identifiers(
    monkeypatch, question, quote, accepted
):
    calls = []

    def respond(request):
        calls.append(request)
        result = {"answers": [{"id": 0, "quote": quote}]} if len(calls) == 1 else {"ids": [0]}
        return httpx.Response(200, json={"message": {"content": json.dumps(result)}})

    use_model_transport(monkeypatch, respond)
    source = Passage(1, quote + " Additional document context.")
    result = local_retrieval.select_answers(question, [source])
    assert [p.text for p in result] == ([quote] if accepted else [])
    assert len(calls) == 2


@MODEL_RUNTIME_REMOVED
def test_rejected_exact_summary_fact_stays_rejected(monkeypatch):
    source = grounded_summary.Source(1, "Logs must be retained for 23 months.")
    calls = []

    def generate(client, instructions, content, schema, *, tokens):
        calls.append(schema.__name__)
        if schema is grounded_summary.Draft:
            return schema(findings=[{"text": source.quote, "source_ids": [0]}])
        return schema(supported_finding_ids=[])

    monkeypatch.setattr(grounded_summary, "_generate", generate)
    assert grounded_summary._explain(None, [source], 6) == []
    assert calls == ["Draft", "Verification"]


def test_summary_never_joins_evidence_across_a_covered_line():
    from app.ai.grounded_layout import summary_passages

    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text(
            (72, 90),
            "The opening part of this statement has no ending\nHIDDEN CONDITION must remain inaccessible.\nThe closing part must not be joined to the opening.",
            fontsize=11,
        )
        page.draw_rect((65, 97, 550, 110), color=None, fill=(1, 1, 1))
        passages = summary_passages(page, page_passages(page))
        assert not any("HIDDEN" in p.text for p in passages)
        assert not any("opening part" in p.text and "closing part" in p.text for p in passages)
        assert any("closing part" in p.text for p in passages)


@pytest.mark.parametrize(
    "qualifier, retained",
    [
        ("normally", "normally"),
        ("usually", "generally"),
        ("often", "frequently"),
        ("sometimes", "occasionally"),
        ("rarely", "seldom"),
    ],
)
@MODEL_RUNTIME_REMOVED
def test_summary_keeps_frequency_scope_even_when_model_verifier_approves(
    monkeypatch, qualifier, retained
):
    source = grounded_summary.Source(
        1, f"Validation {qualifier} completes acceptance testing for the prototype."
    )
    drafts = ["Validation completes acceptance testing for the prototype."]
    calls = []

    def generate(client, instructions, content, schema, *, tokens):
        calls.append(schema.__name__)
        if schema is grounded_summary.Draft:
            return schema(findings=[{"text": drafts[-1], "source_ids": [0]}])
        return schema(supported_finding_ids=[0])

    monkeypatch.setattr(grounded_summary, "_generate", generate)
    assert grounded_summary._explain(None, [source], 6) == []
    assert calls == ["Draft"]
    drafts.append(f"Validation {retained} completes acceptance testing for the prototype.")
    calls.clear()
    assert grounded_summary._explain(None, [source], 6) == [(drafts[-1], [source])]
    assert calls == ["Draft", "Verification"]
