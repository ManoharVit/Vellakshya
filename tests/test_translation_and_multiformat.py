"""
Unit & Integration Tests for Milestone 3:
Multi-Format Document Ingestion & Bilingual Layout-Preserving Translation Subsystems.
"""

from __future__ import annotations

import io

import docx
import fitz
import pytest
from fastapi.testclient import TestClient

from app.ai.models import TranslationRequest
from app.ai.translation import (
    SUPPORTED_LANGUAGES,
    TranslationMemory,
    execute_document_translation,
    split_text_into_segments,
    translate_segment_deterministic,
)
from app.main import app
from app.services.multi_format import (
    detect_document_format,
    parse_csv_to_structure,
    parse_docx_to_structure,
    parse_markdown_to_structure,
    synthesize_pdf_from_structure,
)


@pytest.fixture
def client():
    return TestClient(app)


def test_detect_document_format():
    assert detect_document_format("test.pdf", b"%PDF-1.7\n...") == "pdf"
    assert detect_document_format("doc.docx", b"PK\x03\x04...") == "docx"
    assert detect_document_format("sheet.xlsx", b"PK\x03\x04...") in ("xlsx", "docx")
    assert detect_document_format("data.csv", b"a,b,c\n1,2,3") == "csv"
    assert detect_document_format("notes.md", b"# Header\n- item 1") == "markdown"
    assert detect_document_format("plain.txt", b"plain text line") == "text"


def test_parse_markdown_to_structure():
    md = b"""# Corporate Governance Report
This report outlines enterprise SOC 2 and ISO 27001 compliance.

## Audit Summary
- Identity and Access Management
- Zero Trust Network Architecture

| Control | Status | Evidence |
|---|---|---|
| IAM-01 | Verified | Okta / MFA |
| NET-04 | Passed | TLS 1.3 / mTLS |
"""
    struct = parse_markdown_to_structure(md)
    assert struct["format"] == "markdown"
    assert struct["title"] == "Corporate Governance Report"
    assert struct["table_count"] == 1
    assert any(b["type"] == "heading" for b in struct["blocks"])
    assert any(b["type"] == "list_item" for b in struct["blocks"])
    assert any(b["type"] == "table" for b in struct["blocks"])


def test_parse_csv_to_structure():
    csv_bytes = b"Quarter,Revenue,OperatingMargin\nQ1,$12M,24%\nQ2,$14.5M,26%\nQ3,$16M,28%\n"
    struct = parse_csv_to_structure(csv_bytes)
    assert struct["format"] == "csv"
    assert struct["table_count"] == 1
    table_block = [b for b in struct["blocks"] if b["type"] == "table"][0]
    assert len(table_block["rows"]) == 4  # Header + 3 data rows
    assert table_block["rows"][0] == ["Quarter", "Revenue", "OperatingMargin"]


def test_parse_docx_to_structure():
    doc = docx.Document()
    doc.add_heading("Contract Amendment Agreement", level=1)
    doc.add_paragraph("This amendment governs intellectual property transfer.")
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Party"
    tbl.cell(0, 1).text = "Signatory"
    tbl.cell(1, 0).text = "Acme Corp"
    tbl.cell(1, 1).text = "Jane Doe, CEO"

    buf = io.BytesIO()
    doc.save(buf)
    docx_bytes = buf.getvalue()

    struct = parse_docx_to_structure(docx_bytes)
    assert struct["format"] == "docx"
    assert "Contract Amendment" in struct["title"]
    assert struct["table_count"] == 1
    assert any(b["type"] == "paragraph" for b in struct["blocks"])


def test_synthesize_pdf_from_structure():
    struct = {
        "format": "markdown",
        "title": "Synthesized Test Document",
        "blocks": [
            {"type": "heading", "level": 1, "text": "Section 1: Architecture"},
            {
                "type": "paragraph",
                "text": "This is a high-fidelity synthesized PDF rendering test.",
            },
            {"type": "list_item", "text": "Item A: Multi-Tenant Database Isolation"},
            {"type": "list_item", "text": "Item B: Local-First Privacy Protection"},
            {
                "type": "table",
                "rows": [
                    ["Metric", "Target", "Achieved"],
                    ["P95 Latency", "< 200ms", "45ms"],
                    ["Recall@3", ">= 80%", "92%"],
                ],
            },
        ],
        "table_count": 1,
    }
    pdf_bytes = synthesize_pdf_from_structure(struct, filename="test_doc.md")
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 1000


def test_split_text_into_segments():
    text = """# Section 1
First paragraph here.
Second sentence in paragraph.

- First bullet
- Second bullet

| Col 1 | Col 2 |
|---|---|
| A | B |
"""
    segments = split_text_into_segments(text)
    types = [s["type"] for s in segments]
    assert "heading" in types
    assert "paragraph" in types
    assert "list_item" in types
    assert "table_cell" in types


def test_translation_memory_caching():
    mem = TranslationMemory(max_size=100)
    mem.put(
        "en",
        "es",
        "legal",
        "Force Majeure",
        "fuerza mayor",
        "local_deterministic",
        ["force majeure"],
    )
    cached = mem.get("en", "es", "legal", "Force Majeure")
    assert cached is not None
    assert cached["target_text"] == "fuerza mayor"
    assert cached["glossary_terms"] == ["force majeure"]

    # Test miss on different language or domain
    assert mem.get("en", "fr", "legal", "Force Majeure") is None
    assert mem.get("en", "es", "medical", "Force Majeure") is None


def test_offline_deterministic_translation_glossary():
    # Legal domain
    translated, terms = translate_segment_deterministic(
        "The Force Majeure clause applies under governing law.",
        target_lang="es",
        domain="legal",
    )
    assert "fuerza mayor" in translated.lower()
    assert "ley aplicable" in translated.lower()
    assert "force majeure" in [t.lower() for t in terms]
    assert "governing law" in [t.lower() for t in terms]

    # Financial domain
    translated_fin, terms_fin = translate_segment_deterministic(
        "Quarterly EBITDA and balance sheet performance.",
        target_lang="es",
        domain="financial",
    )
    assert "balance general" in translated_fin.lower()


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("hi", "पृष्ठ 2 देखें. परीक्षण कॉल सफल है. ZX-842."),
        ("te", "2వ పేజీ చూడండి. పరీక్ష కాల్ విజయవంతమైంది. ZX-842."),
    ],
)
def test_offline_glossary_localizes_inline_checklist_phrases(target, expected):
    text, terms = translate_segment_deterministic(
        "Use page 2. A test\u00a0call works. ZX-842.", target
    )
    assert text == expected
    assert terms == ["use page 2", "a test call works"]


@pytest.mark.parametrize(
    "source",
    [
        "A fİnal review",
        "Check ſcreen share",
        "Use page 2 – 4.",
        "Use page 2-4.",
        "Use page 2 / 3.",
        "Use page 2.5.",
        "Use page 2, 3.",
        "Minutes",
        "Two minutes remain. ZX-842.",
    ],
)
def test_offline_glossary_preserves_unicode_lookalikes_and_ambiguous_text(source):
    assert translate_segment_deterministic(source, "hi") == (source, [])


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("hi", "15 मिनट. बैठक का कार्यवृत्त."),
        ("te", "15 నిమిషాలు. సమావేశపు కార్యవివరాలు."),
    ],
)
def test_offline_glossary_distinguishes_duration_and_meeting_records(target, expected):
    assert translate_segment_deterministic("15 minutes. Meeting minutes.", target) == (
        expected,
        ["15 minutes", "meeting minutes"],
    )


def test_pdf_upload_glossary_applies_phrases_inside_sentences(client):
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((40, 60), "Use page 2. A test call works.")
        pdf = document.tobytes()

    response = client.post(
        "/api/ai/translate/file",
        files={"file": ("checklist.pdf", pdf, "application/pdf")},
        data={"source_language": "en", "target_language": "hi"},
    )
    assert response.status_code == 200
    result = response.json()
    assert result["translated_text"] == "पृष्ठ 2 देखें. परीक्षण कॉल सफल है."
    assert result["changed_segments"] == 1
    assert result["complete_translation"] is False


def test_telugu_offline_glossary_reports_partial_coverage():
    req = TranslationRequest(
        selected_text="Annual Compliance Report\nThis sentence has no curated match.",
        source_language="en-US",
        target_language="te-IN",
        domain="general",
        allow_external_ai=False,
    )

    res = execute_document_translation(req)

    assert SUPPORTED_LANGUAGES["te"] == "Telugu (తెలుగు)"
    assert res.target_language == "te"
    assert res.target_language_name == "Telugu (తెలుగు)"
    assert "వార్షిక అనుగుణత నివేదిక" in res.translated_text
    assert res.operation == "offline_glossary"
    assert res.changed_segments == 1
    assert res.unchanged_segments == 1
    assert res.coverage_percent == 50.0
    assert res.complete_translation is False
    assert [segment.changed for segment in res.segments] == [True, False]


def test_offline_glossary_preserves_unmatched_telugu_unicode_and_removes_controls():
    source = "తెలుగు పాఠ్యం\x00 — కుటుంబం 👨‍👩‍👧‍👦"
    req = TranslationRequest(
        selected_text=source,
        source_language="te",
        target_language="es",
        domain="general",
        allow_external_ai=False,
    )

    res = execute_document_translation(req)

    assert "\x00" not in res.original_text
    assert "తెలుగు పాఠ్యం" in res.original_text
    assert "👨‍👩‍👧‍👦" in res.original_text
    assert res.translated_text == res.original_text
    assert res.changed_segments == 0
    assert res.coverage_percent == 0.0


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("target_language", "not a language", "Invalid language code"),
        ("target_language", "xx", "No deterministic glossary pack"),
        ("source_language", "../en", "Invalid language code"),
        ("domain", "unknown-domain", "Unknown glossary domain"),
    ],
)
def test_offline_glossary_rejects_malformed_or_unsupported_configuration(field, value, message):
    data = {
        "selected_text": "Annual Compliance Report",
        "source_language": "en",
        "target_language": "te",
        "domain": "general",
        field: value,
    }
    with pytest.raises(ValueError, match=message):
        execute_document_translation(TranslationRequest(**data))


def test_offline_glossary_rejects_empty_content():
    with pytest.raises(ValueError, match="No content"):
        execute_document_translation(
            TranslationRequest(selected_text="\x00\r\n\t", target_language="te")
        )


def test_translation_memory_is_defensive_at_capacity():
    with pytest.raises(ValueError, match="at least 1"):
        TranslationMemory(max_size=0)

    memory = TranslationMemory(max_size=1)
    memory.put("en", "te", "general", "Status", "స్థితి", "local_deterministic", ["status"])
    cached = memory.get("en", "te", "general", "Status")
    assert cached is not None
    cached["target_text"] = "mutated by caller"
    assert memory.get("en", "te", "general", "Status")["target_text"] == "స్థితి"

    memory.put("en", "te", "general", "Date", "తేదీ", "local_deterministic", ["date"])
    assert memory.size() == 1
    assert memory.get("en", "te", "general", "Date")["target_text"] == "తేదీ"


def test_translation_local_first_privacy_gate_f13():
    req = TranslationRequest(
        selected_text="Annual Compliance Report\nEnd-to-end data encryption at rest and in transit",
        target_language="es",
        domain="technical",
        allow_external_ai=False,  # Strict zero-egress requirement
    )
    res = execute_document_translation(req)
    assert res.provider == "local_deterministic"
    assert res.target_language == "es"
    assert res.target_language_name == "Spanish (Español)"
    assert res.total_segments >= 2
    # Check that phrase mapping or glossary worked offline
    assert (
        "Informe Anual de Cumplimiento" in res.translated_text or "Cifrado" in res.translated_text
    )


def test_typographic_expansion_and_font_scaling():
    req = TranslationRequest(
        selected_text="Short title",
        target_language="es",
        domain="general",
        allow_external_ai=False,
    )
    res = execute_document_translation(req)
    assert res.average_expansion_factor > 0.0
    for seg in res.segments:
        assert 0.70 <= seg.suggested_font_scale <= 1.0


def test_api_translate_endpoint(client):
    payload = {
        "selected_text": "Annual Compliance Report\nKey Controls and governing law.",
        "target_language": "es",
        "domain": "legal",
        "allow_external_ai": False,
        "scope": "selection",
    }
    resp = client.post("/api/ai/translate", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["target_language"] == "es"
    assert data["provider"] == "local_deterministic"
    assert data["total_segments"] >= 2
    assert (
        "fuerza mayor" in data["translated_text"]
        or "ley aplicable" in data["translated_text"]
        or "Informe" in data["translated_text"]
    )


def test_api_translate_glossaries_endpoint(client):
    resp = client.get("/api/ai/translate/glossaries")
    assert resp.status_code == 200
    data = resp.json()
    assert "supported_languages" in data
    assert "legal" in data["domains"]
    assert "financial" in data["domains"]
    assert "es" in data["supported_languages"]
    assert data["supported_languages"]["te"] == "Telugu (తెలుగు)"
    assert data["operation"] == "offline_glossary"
    assert data["complete_translation"] is False


def test_api_translate_rejects_unsupported_target_language(client):
    resp = client.post(
        "/api/ai/translate",
        json={
            "selected_text": "Annual Compliance Report",
            "source_language": "en",
            "target_language": "xx",
            "domain": "general",
            "allow_external_ai": False,
        },
    )
    assert resp.status_code == 422
    assert "No deterministic glossary pack" in resp.json()["detail"]


def test_api_ingest_multi_format_markdown(client):
    md_content = b"# Security Whitepaper\n\nCloud multi-tenancy and data isolation protocols."
    files = {"file": ("whitepaper.md", md_content, "text/markdown")}
    resp = client.post("/api/ai/ingest-multi-format?allow_external_ai=false", files=files)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    assert data["detected_format"] == "MARKDOWN"
    assert data["page_count"] >= 1
    assert data["chunks_count"] >= 1
    assert "doc_id" not in data or data["document_id"].startswith("mf_")

    # Verify download of synthesized PDF
    dl_resp = client.get(f"/api/ai/documents/{data['document_id']}/download")
    assert dl_resp.status_code == 200
    assert dl_resp.headers["content-type"] == "application/pdf"
    assert dl_resp.content.startswith(b"%PDF-")


def test_api_translate_tenant_isolation_f05(client):
    # Ingest a document under a specific tenant user
    md_content = b"# Confidential M&A Brief\nFinancial terms and valuation."
    files = {"file": ("ma_brief.md", md_content, "text/markdown")}
    headers = {"X-User-Id": "corp_exec_99"}
    resp = client.post(
        "/api/ai/ingest-multi-format?allow_external_ai=false",
        files=files,
        headers=headers,
    )
    assert resp.status_code == 200
    doc_id = resp.json()["document_id"]

    # Anonymous user querying authenticated document should receive 401
    anon_resp = client.post(
        "/api/ai/translate",
        json={"document_id": doc_id, "target_language": "es"},
    )
    assert anon_resp.status_code == 401

    # Unauthorized cross-tenant user should receive 403
    cross_resp = client.post(
        "/api/ai/translate",
        json={"document_id": doc_id, "target_language": "es"},
        headers={"X-User-Id": "attacker_user_12"},
    )
    assert cross_resp.status_code == 403

    # Legitimate owner should succeed
    owner_resp = client.post(
        "/api/ai/translate",
        json={"document_id": doc_id, "target_language": "es"},
        headers={"X-User-Id": "corp_exec_99"},
    )
    assert owner_resp.status_code == 200
    assert owner_resp.json()["target_language"] == "es"


def test_synthesized_table_preserves_long_and_multiline_cells_across_pages():
    long_id = "ID" + "ABCDEFGH" * 12 + "UNIQUESUFFIX"
    notes = "\n".join(f"note-{n:03d}" for n in range(120))  # taller than one page
    rows = [["Identifier", "Notes"], [long_id, notes], ["after-one", "x"], ["after-two", "y"]]

    pdf_bytes = synthesize_pdf_from_structure(
        {"format": "csv", "blocks": [{"type": "table", "rows": rows}]}
    )

    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        assert len(doc) > 1
        words = [
            (p, fitz.Rect(w[:4]), w[4])
            for p, page in enumerate(doc)
            for w in page.get_text("words")
        ]

    divider = 54 + 487 / 2
    body = [(p, r, w) for p, r, w in words if r.y1 < 788]
    id_parts = [
        w
        for _, r, w in body
        if r.x0 < divider and (w.startswith("ID") or "ABCD" in w or "SUFFIX" in w)
    ]
    assert len(id_parts) > 1
    assert "".join(id_parts) == long_id
    assert all(r.x1 <= divider for _, r, w in body if w in id_parts)

    found_notes = [(p, r, w) for p, r, w in body if w.startswith("note-")]
    assert [w for _, _, w in found_notes] == notes.split("\n")

    position = {w: (p, r.y0) for p, r, w in body}
    last_note, first, second = position["note-119"], position["after-one"], position["after-two"]
    assert last_note < first < second
    if last_note[0] == first[0]:
        assert first[1] - last_note[1] == pytest.approx(20)
    assert (second[0], second[1] - first[1]) == (first[0], pytest.approx(20))


def test_synthesized_wide_table_keeps_cells_apart():
    rows = [[f"value-{n:02d}-end" for n in range(30)]]

    pdf_bytes = synthesize_pdf_from_structure(
        {"format": "csv", "blocks": [{"type": "table", "rows": rows}]}
    )

    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        words = [fitz.Rect(w[:4]) for w in doc[0].get_text("words")]
        text = doc[0].get_text().replace("\n", "")

    assert all(cell in text for cell in rows[0])
    # Every word stays inside one of the equal-width columns of its 12-column group.
    column = 487 / 12
    for word in words:
        if word.y0 > 150 and word.y1 < 788:
            assert int((word.x0 - 54) // column) == int((word.x1 - 54) // column) < 12
