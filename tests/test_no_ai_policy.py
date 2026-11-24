from __future__ import annotations

from pathlib import Path

import httpx
import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.ai import grounded_summary
from app.ai.embeddings import EmbeddingProviderError, get_embedding_with_metadata
from app.ai.grounded import answer_pdf, report_pdf
from app.ai.models import RAGQueryRequest, SummarizeRequest, TranslationRequest
from app.ai.summarizer import summarize_pdf_document
from app.ai.translation import execute_document_translation
from app.main import app


def _pdf(text: str = "Approved budget: 47 credits.\nThe team must finish the review.") -> bytes:
    with fitz.open() as document:
        page = document.new_page()
        for index, line in enumerate(text.splitlines()):
            page.insert_text((50, 72 + index * 22), line, fontsize=11)
        return document.tobytes()


def test_model_assistance_cannot_be_enabled_by_environment(monkeypatch) -> None:
    monkeypatch.setenv("DOCUMENT_AI_PROVIDER", "ollama")
    monkeypatch.setenv("VELLAKSHYA_LOCAL_SUMMARY", "1")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    assert grounded_summary.enabled() is False


@pytest.mark.parametrize(
    ("schema", "payload"),
    [
        (RAGQueryRequest, {"document_id": "doc", "query": "What?", "allow_external_ai": True}),
        (SummarizeRequest, {"selected_text": "Fact.", "allow_external_ai": True}),
        (TranslationRequest, {"selected_text": "Fact.", "allow_external_ai": True}),
    ],
)
def test_request_models_reject_external_ai(schema, payload) -> None:
    with pytest.raises(ValidationError):
        schema.model_validate(payload)


def test_external_embedding_and_summary_requests_fail_closed() -> None:
    with pytest.raises(EmbeddingProviderError, match="disabled"):
        get_embedding_with_metadata("document fact", allow_external=True)
    with pytest.raises(ValueError, match="disabled"):
        summarize_pdf_document(_pdf(), allow_external_ai=True)


def test_pdf_analysis_and_summary_make_no_network_requests(monkeypatch) -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("Document analysis attempted a network request.")

    monkeypatch.setattr("urllib.request.urlopen", forbidden)
    monkeypatch.setattr(httpx.Client, "request", forbidden)

    data = _pdf()
    answer = answer_pdf(data, "What is the approved budget?")
    report = report_pdf(data, "all", "medium")

    assert answer.answer == "Approved budget: 47 credits."
    assert answer.citations[0].page == 1
    assert report.page_count == 1
    assert report.summary_mode == "extractive"


def test_offline_glossary_makes_no_network_requests(monkeypatch) -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("Offline glossary processing attempted a network request.")

    monkeypatch.setattr("urllib.request.urlopen", forbidden)
    monkeypatch.setattr(httpx.Client, "request", forbidden)

    result = execute_document_translation(
        TranslationRequest(
            selected_text="Annual Compliance Report\nUse page 2. ZX-842.\n\nUnmatched తెలుగు text.",
            source_language="en",
            target_language="te",
            domain="general",
            allow_external_ai=False,
        )
    )

    assert "వార్షిక అనుగుణత నివేదిక" in result.translated_text
    assert "2వ పేజీ చూడండి. ZX-842." in result.translated_text
    assert result.complete_translation is False
    assert result.coverage_percent == 66.67


@pytest.mark.parametrize(
    ("path", "parameter"),
    [
        ("/api/ai/ingest", "query"),
        ("/api/ai/ingest-multi-format", "query"),
        ("/api/ai/summarize/file", "form"),
        ("/api/ai/translate/file", "form"),
    ],
)
def test_file_endpoints_reject_external_ai(path: str, parameter: str) -> None:
    kwargs = {"files": {"file": ("fixture.pdf", _pdf(), "application/pdf")}}
    if parameter == "query":
        path += "?allow_external_ai=true"
    else:
        kwargs["data"] = {"allow_external_ai": "true"}
    with TestClient(app) as client:
        response = client.post(path, **kwargs)
    assert response.status_code == 422


def test_user_interface_uses_no_ai_product_names() -> None:
    html = (Path(__file__).parents[1] / "app/static/index.html").read_text()
    assert "PDF Analysis" in html
    assert "Extractive Summary" in html
    assert "Offline Language Tools" in html
    for retired in (
        "AI Chat",
        "Smart Summarizer",
        "AI Document Assistant",
        "Chat with Document",
        "Translate Document",
    ):
        assert retired not in html
