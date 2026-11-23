"""Acceptance checks for PDF editing and deterministic document analysis."""

import re

import fitz
import pytest
from fastapi.testclient import TestClient

from app.ai import router as ai_router
from app.main import app


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(ai_router, "_TRANSIENT_PDF_STORE", {})
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def pdf_with_pages(*page_lines):
    with fitz.open() as doc:
        for lines in page_lines:
            page = doc.new_page(width=612, height=792)
            for y, text in lines:
                page.insert_text((54, y), text, fontsize=12)
        return doc.tobytes()


def post_pdf(api, endpoint, pdf, **fields):
    return api.post(
        endpoint,
        files={"file": ("synthetic.pdf", pdf, "application/pdf")},
        data=fields,
    )


@pytest.fixture
def repetitive_pdf():
    pages = [
        [
            (
                72 + row * 22,
                "The operational audit confirmed the standard reconciliation procedure.",
            )
            for row in range(4)
        ]
        for _ in range(25)
    ]
    pages[-1].append((210, "LateBeacon requires emergency restoration before the deadline."))
    return pdf_with_pages(*pages)


def test_large_offline_summary_obeys_short_budget(api, repetitive_pdf):
    response = post_pdf(
        api,
        "/api/ai/summarize/file",
        repetitive_pdf,
        allow_external_ai="false",
        length="short",
        output_format="bullet_points",
    )
    assert response.status_code == 200
    data = response.json()
    assert data["page_count"] == 25
    assert data["model_used"] == "offline-extractive-v1"
    bullets = re.findall(r"(?m)^[-*] (.+)", data["summary"])
    assert 1 <= len(bullets) <= 3
    assert len(set(bullets)) == len(bullets)


@pytest.mark.parametrize("invalid_range", ["999", "5-2", "invalid"])
def test_invalid_summary_scope_is_rejected(api, repetitive_pdf, invalid_range):
    response = post_pdf(api, "/api/ai/summarize/file", repetitive_pdf, page_range=invalid_range)
    assert response.status_code in {400, 422}


@pytest.mark.parametrize("kind", ["corrupt", "encrypted"])
def test_bad_pdf_is_rejected_without_retaining_upload(api, kind):
    if kind == "corrupt":
        payload = b"%PDF-1.7\nThis is not a readable PDF."
    else:
        with fitz.open() as doc:
            doc.new_page()
            payload = doc.tobytes(
                encryption=fitz.PDF_ENCRYPT_AES_256,
                owner_pw="synthetic-owner",
                user_pw="synthetic-reader",
            )
    response = post_pdf(api, "/api/ai/summarize/file", payload)
    assert response.status_code in {400, 415, 422}
    assert ai_router._TRANSIENT_PDF_STORE == {}


def test_one_shot_summary_does_not_retain_raw_pdf(api, repetitive_pdf):
    response = post_pdf(api, "/api/ai/summarize/file", repetitive_pdf)
    assert response.status_code == 200
    assert ai_router._TRANSIENT_PDF_STORE == {}


def test_external_summary_request_is_rejected(api, repetitive_pdf):
    response = post_pdf(api, "/api/ai/summarize/file", repetitive_pdf, allow_external_ai="true")
    assert response.status_code == 422


def test_replacement_preserves_pdf_copy_order(api):
    pdf = pdf_with_pages([(100, "Start PLACEHOLDER1 end of paragraph."), (760, "Footer.")])
    response = post_pdf(
        api,
        "/api/edit/replace-text",
        pdf,
        search_text="PLACEHOLDER1",
        replacement_text="REPLACEMENT1",
    )
    assert response.status_code == 200
    with fitz.open(stream=response.content, filetype="pdf") as edited:
        assert "Start REPLACEMENT1 end of paragraph." in edited[0].get_text()


def test_inserted_currency_and_punctuation_survive_extraction(api):
    pdf = pdf_with_pages([(100, "Existing document text.")])
    text = "₹500 — café, naïve"
    response = post_pdf(
        api,
        "/api/edit/insert-text",
        pdf,
        page="1",
        text=text,
        x="54",
        y="160",
    )
    assert response.status_code == 200
    with fitz.open(stream=response.content, filetype="pdf") as edited:
        assert text in edited[0].get_text()


def test_image_only_summary_reports_no_text(api):
    with fitz.open() as doc:
        page = doc.new_page()
        pixel = fitz.Pixmap(fitz.csRGB, 2, 2, bytes([128] * 12), False)
        page.insert_image(fitz.Rect(60, 60, 100, 100), pixmap=pixel)
        doc_bytes = doc.tobytes()
    response = post_pdf(api, "/api/ai/summarize/file", doc_bytes)
    assert response.status_code == 200
    assert "Insufficient textual content" in response.json()["summary"]


def test_query_external_embedding_request_is_rejected(api):
    pdf = pdf_with_pages([(100, "Solar research confirmed that battery output was stable.")])
    ingest = api.post(
        "/api/ai/ingest?allow_external_ai=true",
        files={"file": ("synthetic.pdf", pdf, "application/pdf")},
    )
    assert ingest.status_code == 422


def test_long_pdf_replacement_preserves_full_text_within_right_margin(api):
    with fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((410, 100), "Short statement.")
        page.insert_text((410, 130), "Following text.")
        source = doc.tobytes()
    replacement = "The replacement statement should wrap within the available space."
    response = post_pdf(
        api,
        "/api/edit/replace-text",
        source,
        search_text="Short statement.",
        replacement_text=replacement,
    )
    assert response.status_code == 200
    with fitz.open(stream=response.content, filetype="pdf") as edited:
        output = " ".join(edited[0].get_text(sort=True).split())
        assert replacement in output
        assert "Following text." in output


def test_insert_overflow_preserves_lines_and_footer(api):
    pdf = pdf_with_pages([(760, "Page one footer.")], [(60, "Page two body.")])
    text = "\n".join(f"Visible overflow line {line}." for line in range(1, 6))
    response = post_pdf(
        api,
        "/api/edit/insert-text",
        pdf,
        page="1",
        text=text,
        x="54",
        y="744",
    )
    assert response.status_code == 200
    with fitz.open(stream=response.content, filetype="pdf") as edited:
        assert "Page one footer." in edited[0].get_text()
        assert "Visible overflow line 5." in edited[1].get_text()
