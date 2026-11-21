"""Acceptance checks for general document context, ownership and truthful failures."""

from __future__ import annotations

import asyncio
import json

import fakeredis
import httpx
import pymupdf
import pytest

from app.ai.grounded import CANNOT_ANSWER, answer_pdf
from app.ai.prepared_pdf import PreparedPdf, iter_vectors, prepare_pdf
from app.services import forms


def make_sections(title: str, first: list[str], continued: list[str], following: str) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((54, 70), title, fontsize=18)
        for i, line in enumerate(first):
            page.insert_text((54, 110 + 28 * i), "- " + line, fontsize=11)
        page = doc.new_page()
        for i, line in enumerate(continued):
            page.insert_text((54, 60 + 28 * i), "- " + line, fontsize=11)
        page.insert_text((54, 210), "Other information", fontsize=18)
        page.insert_text((54, 245), following, fontsize=11)
        return doc.tobytes()


@pytest.mark.parametrize(
    ("title", "first", "continued"),
    [
        (
            "Required Qualifications",
            ["A postgraduate degree.", "Five years of engineering."],
            ["Client leadership experience."],
        ),
        (
            "Storage Conditions",
            ["Keep the container below 18 degrees.", "Avoid direct sunlight."],
            ["Retain the batch label."],
        ),
        (
            "Departure Checklist",
            ["Check the pressure gauge.", "Record the fuel level."],
            ["Lock the rear hatch."],
        ),
    ],
)
def test_section_answers_include_continuation_and_exclude_next_section(title, first, continued):
    pdf = make_sections(title, first, continued, "A replacement is optional.")
    result = answer_pdf(pdf, "What are the " + title.lower() + "?")
    for item in first + continued:
        assert item in result.answer
    assert "replacement" not in result.answer
    assert {c.page for c in result.citations} == {1, 2}
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        for c in result.citations:
            assert c.quote in " ".join(doc[c.page - 1].get_text().split())
    assert answer_pdf(pdf, "What is the tuition fee?").answer == CANNOT_ANSWER


def test_heading_without_body_is_never_a_section_answer():
    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 70), "Required Qualifications", fontsize=18)
        result = answer_pdf(doc.tobytes(), "What are the required qualifications?")
        assert result.answer == CANNOT_ANSWER
        assert not result.citations


def test_source_index_declares_its_actual_vector_space():
    data = make_sections(
        "Preparation", ["Carry clean water."], ["Label the sample."], "No other steps."
    )
    result = PreparedPdf.model_validate_json(prepare_pdf(data))
    assert result.embedding_model == "local-deterministic-hash-v1"
    assert len(result.contexts) == len(result.terms) == len(list(iter_vectors(result)))


def test_flattened_form_has_no_widgets_and_keeps_visible_value():
    with pymupdf.open() as doc:
        page = doc.new_page()
        widget = pymupdf.Widget()
        widget.field_name = "decision"
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        widget.rect = pymupdf.Rect(50, 60, 260, 95)
        page.add_widget(widget)
        result = forms.fill_form_fields(doc.tobytes(), {"decision": "Approved"}, flatten=True)
    with pymupdf.open(stream=result, filetype="pdf") as flattened:
        assert list(flattened[0].widgets()) == []
        assert "Approved" in flattened[0].get_text()


def test_separate_queue_instance_reads_shared_input(monkeypatch, tmp_path):
    from app.services import queue

    server = fakeredis.FakeServer()
    monkeypatch.setattr(queue, "ARTIFACTS_DIR", tmp_path)
    monkeypatch.setattr(
        queue.JobQueue, "_init_redis_client", lambda self: fakeredis.FakeRedis(server=server)
    )
    api, worker = queue.JobQueue(), queue.JobQueue()

    async def sandbox(**kwargs):
        assert kwargs["pdf_bytes"] == b"%PDF-test"
        return b"<html>complete</html>", "text/html", {"duration_ms": 1}

    monkeypatch.setattr(queue, "run_sandboxed_task", sandbox)

    async def run():
        job = await api.enqueue("html_fixed", b"%PDF-test", filename="../contract.pdf")
        payload = json.loads(worker.client.rpop("jobs:queue"))
        await worker._execute_job(worker.get_job(job.id), payload["params"])
        assert api.get_job(job.id).status == "succeeded"
        assert api.get_job_artifact(job.id)[0] == b"<html>complete</html>"
        assert not (tmp_path / job.id / "input.pdf").exists()

    asyncio.run(run())


def test_legacy_rag_does_not_attach_a_citation_to_a_fabricated_claim(monkeypatch):
    from app.ai import rag
    from app.ai.models import DocumentChunk

    chunk = DocumentChunk(
        id="test-chunk",
        document_id="test-doc",
        page=1,
        rects=[],
        page_w=600,
        page_h=800,
        rotation=0,
        content="The archive opens on Friday.",
    )
    monkeypatch.setattr(rag, "get_cached_answer", lambda key: None)
    monkeypatch.setattr(rag, "set_cached_answer", lambda *args: None)
    monkeypatch.setattr(rag, "hybrid_search", lambda *args, **kw: [chunk])
    monkeypatch.setattr(
        rag,
        "_call_llm_with_fallback",
        lambda *args, **kw: ("The archive opens on Monday.", ["test-chunk"], "mock", 0, 0),
    )
    result = rag.answer_question_with_citations(None, "test-doc", "When does the archive open?")
    assert result.answer == CANNOT_ANSWER and not result.citations
    assert result.grounding.score == 0


def test_semantic_queries_filter_irrelevant_vectors_before_model_calls(monkeypatch):
    from app.ai import local_retrieval, prepared_pdf
    from app.ai.grounded_layout import Passage

    p = Passage(1, "Education requires a postgraduate degree.")
    document = PreparedPdf(
        page_count=1,
        passages=[p],
        contexts=[p],
        report_passages=[],
        textless_pages=[],
        scans={},
        terms=[{"education": 1}],
        vectors=[[0.4, 0.916515]],
        embedding_model=local_retrieval.EMBED_MODEL,
    )
    monkeypatch.setattr(local_retrieval, "embed", lambda *args, **kw: [[1.0, 0.0]])
    assert prepared_pdf.find_evidence(document, "What is the tuition fee?") == []


def test_benchmark_status_is_derived_from_measured_values():
    from scripts.generate_eval_report import generate_markdown_table

    table = generate_markdown_table(
        dict(
            retrieval_hit_rate_at_3=0,
            golden_questions_count=2,
            retrieval_p95_latency_ms=500,
            pii_detection_recall=0,
            pii_documents_count=2,
            pii_redaction_completeness="Not measured",
            prompt_injection_immunity="Not measured",
        )
    )
    assert table.count("**FAIL**") == 3
    assert table.count("**UNVERIFIED**") == 2
    assert "**PASS**" not in table


def test_quoted_answer_resolves_source_id_from_exact_evidence(monkeypatch):
    from app.ai import local_retrieval
    from app.ai.grounded_layout import Passage

    responses = [
        {"answers": [{"id": 0, "quote": "The permit expires on 8 June 2032."}]},
        {"ids": [0]},
    ]

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def post(self, url, **kwargs):
            return httpx.Response(
                200,
                request=httpx.Request("POST", "http://localhost" + url),
                json={"message": {"content": json.dumps(responses.pop(0))}},
            )

    monkeypatch.setattr(local_retrieval.httpx, "Client", lambda **kw: Client())
    sources = [
        Passage(1, "The permit is issued by the harbor office."),
        Passage(9, "The permit expires on 8 June 2032."),
    ]
    result = local_retrieval.select_answers("When does the permit expire?", sources)
    assert len(result) == 1 and result[0].page == 9
    assert result[0].text == sources[1].text


def test_lexical_evidence_survives_a_low_dense_score(monkeypatch):
    from app.ai import local_retrieval, prepared_pdf
    from app.ai.grounded_layout import Passage

    relevant = Passage(2, "The permit was renewed on 8 June 2032.")
    unrelated = [Passage(i + 3, "Unrelated harbor inventory.") for i in range(10)]
    docs = [relevant, *unrelated]
    indexed = prepared_pdf.PreparedPdf(
        page_count=12,
        passages=docs,
        contexts=docs,
        report_passages=[],
        textless_pages=[],
        scans={},
        terms=[{"permit": 1, "renewed": 1}, *[{"inventory": 1} for _ in unrelated]],
        vectors=[[0.1, 0.994987] for _ in docs],
        embedding_model=local_retrieval.EMBED_MODEL,
    )
    monkeypatch.setattr(local_retrieval, "embed", lambda *a, **k: [[1.0, 0.0]])
    results = prepared_pdf.find_evidence(indexed, "When was the permit renewed?")
    assert results == [relevant]


def test_source_binding_recovers_pdf_ligatures_and_wrapped_words():
    from app.ai.local_retrieval import source_span

    original = "The method ﬁlters unimpor- tant frames from the sequence."
    assert source_span("filters unimportant frames", original) == "ﬁlters unimpor- tant frames"
    assert source_span("filters important frames", original) is None
    assert source_span("The fee is 80 credits", "The fee is 40 credits") is None


def test_report_retains_unpunctuated_label_value_facts():
    from app.ai.prepared_pdf import prepare_pdf, report_prepared

    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((54, 70), "Release Details", fontsize=18)
        page.insert_text((54, 110), "Release owner: Morgan Chen")
        page.insert_text((54, 140), "Status: APPROVED FOR REVIEW")
        report = report_prepared(prepare_pdf(pdf.tobytes()), "all", "short")

    quotes = [citation.quote for section in report.sections for citation in section.citations]
    assert "Release owner: Morgan Chen" in quotes
    assert "Status: APPROVED FOR REVIEW" in quotes
    assert "Release Details" not in quotes


def test_short_named_list_survives_paragraph_embedding_dilution(monkeypatch):
    from app.ai import local_retrieval, prepared_pdf
    from app.ai.grounded_layout import Passage

    sentence = Passage(
        1, "We evaluate the proposed method on CedarQA, BirchQA and PineQA benchmarks."
    )
    distractor = Passage(7, "The evaluation metrics are precision and recall.")
    indexed = prepared_pdf.PreparedPdf(
        page_count=7,
        passages=[sentence, distractor],
        contexts=[distractor],
        report_passages=[],
        textless_pages=[],
        scans={},
        terms=[{"evaluation": 1, "metric": 1, "precision": 1, "recall": 1}],
        vectors=[[1.0, 0.0]],
        embedding_model=local_retrieval.EMBED_MODEL,
    )
    monkeypatch.setattr(local_retrieval, "embed", lambda *a, **k: [[1.0, 0.0]])
    assert (
        prepared_pdf.find_evidence(indexed, "Which benchmarks evaluate the proposed method?")[0]
        == sentence
    )


def test_semantic_selector_rejects_a_section_label_as_an_answer(monkeypatch):
    from app.ai import local_retrieval
    from app.ai.grounded_layout import Passage

    responses = [{"answers": [{"id": 0, "quote": "A. Harbor Safety Network"}]}, {"ids": [0]}]

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def post(self, url, **kwargs):
            return httpx.Response(
                200,
                request=httpx.Request("POST", "http://localhost" + url),
                json={"message": {"content": json.dumps(responses.pop(0))}},
            )

    monkeypatch.setattr(local_retrieval.httpx, "Client", lambda **kw: Client())
    assert (
        local_retrieval.select_answers(
            "What is the purpose of the Harbor Safety Network?",
            [Passage(1, "A. Harbor Safety Network The network monitors weather alerts.")],
        )
        == []
    )
