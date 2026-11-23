"""Exact-font replacement contracts, using a generated font with independent glyph data."""

import json
from io import BytesIO
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont

from app.main import app
from app.services import editor, pdf_fonts


def fixture_font(
    family="VellaFontFixture",
    style="Regular",
    ps_name="VellaFontFixture-Regular",
    extra_chars="",
    width_offset=0,
):
    chars = " ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789:.,-₹é" + extra_chars
    chars = "".join(dict.fromkeys(chars))
    names = [".notdef"] + [f"uni{ord(c):04X}" for c in chars]
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(names)
    builder.setupCharacterMap({ord(c): name for c, name in zip(chars, names[1:])})
    glyphs = {}
    metrics = {}
    for index, name in enumerate(names):
        pen = TTGlyphPen(None)
        width = 400 + width_offset + index % 7 * 30
        if name not in {".notdef", "uni0020"}:
            pen.moveTo((40, 0))
            pen.lineTo((width - 40, 0))
            pen.lineTo((width - 80, 700))
            pen.lineTo((40, 700))
            pen.closePath()
        glyphs[name] = pen.glyph()
        metrics[name] = (width, 0)
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics(metrics)
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable(
        {
            "familyName": family,
            "styleName": style,
            "uniqueFontIdentifier": ps_name,
            "fullName": f"{family} {style}",
            "psName": ps_name,
        }
    )
    builder.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    builder.setupPost()
    builder.setupMaxp()
    out = BytesIO()
    builder.save(out)
    return out.getvalue()


def make_pdf(subset=False, alphabet=True):
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=400)
        page.insert_font(fontname="Embedded", fontbuffer=fixture_font())
        page.insert_text(
            (60, 95), "Lead TARGET tail.", fontname="Embedded", fontsize=16, color=(0.1, 0.3, 0.6)
        )
        if alphabet:
            page.insert_text(
                (60, 150),
                "ABCDEFGHIJKLMNOPQRSTUVWXYZ abcdefghijklmnopqrstuvwxyz 0123456789 ₹ é",
                fontname="Embedded",
                fontsize=9,
            )
        if subset:
            doc.subset_fonts()
        return doc.tobytes()


def spans(pdf):
    return [
        s
        for b in pdf[0].get_text("dict")["blocks"]
        for line in b.get("lines", [])
        for s in line["spans"]
    ]


def embedded_tables(pdf, prefix):
    resource = next(r for r in pdf[0].get_fonts() if r[4].startswith(prefix))
    with TTFont(BytesIO(pdf.extract_font(resource[0])[3])) as font:
        return {tag: font.getTableData(tag) for tag in ("glyf", "hmtx")}


@pytest.mark.parametrize("subset", [False, True])
@pytest.mark.parametrize("replacement", ["UPDATE", "TARGETTARGET", "café ₹500"])
def test_replacement_and_shifted_words_reuse_original_glyph_program(subset, replacement):
    source = make_pdf(subset)
    with pymupdf.open(stream=source, filetype="pdf") as original:
        before = next(s for s in spans(original) if "TARGET" in s["text"])
        tables = embedded_tables(original, "Embedded")
    result, count = editor.replace_text(source, "TARGET", replacement)
    with pymupdf.open(stream=result, filetype="pdf") as edited:
        after = next(s for s in spans(edited) if replacement in s["text"])
        assert count == 1
        assert "TARGET" not in edited[0].get_text() or "TARGET" in replacement
        assert after["size"] == pytest.approx(before["size"])
        assert after["origin"][1] == pytest.approx(before["origin"][1])
        assert after["color"] == before["color"]
        assert embedded_tables(edited, "VellaOriginal") == tables
        assert "tail." in edited[0].get_text()
        assert all("Vella" in s["font"] for s in spans(edited))
        assert "\ufffd" not in edited[0].get_text()


@pytest.mark.parametrize("subset", [False, True])
def test_identity_replacement_keeps_rendered_glyphs_and_geometry(subset):
    source = make_pdf(subset)
    result, count = editor.replace_text(source, "TARGET", "TARGET")
    with (
        pymupdf.open(stream=source, filetype="pdf") as original,
        pymupdf.open(stream=result, filetype="pdf") as edited,
    ):
        assert count == 1
        first = original[0].get_pixmap(matrix=pymupdf.Matrix(2, 2))
        second = edited[0].get_pixmap(matrix=pymupdf.Matrix(2, 2))
        # RGB is extracted as 8-bit values; reinsertion can round a channel by one.
        # A font, glyph, or position change creates much larger pixel differences.
        assert max(abs(a - b) for a, b in zip(first.samples, second.samples)) <= 1
        assert bytes(value < 200 for value in first.samples) == bytes(
            value < 200 for value in second.samples
        )


def test_subset_without_requested_glyph_rejects_before_returning_modified_pdf():
    source = make_pdf(subset=True, alphabet=False)
    with pytest.raises(editor.PdfEditError, match="does not contain all replacement characters"):
        editor.replace_text(source, "TARGET", "ZEBRA")
    with pymupdf.open(stream=source, filetype="pdf") as original:
        assert "TARGET" in original[0].get_text()


@pytest.mark.parametrize("replacement", ["ZEBRA", "café ₹500", "हिन्दी 中文"])
def test_subset_recovers_exact_installed_face_offline(tmp_path, monkeypatch, replacement):
    (tmp_path / "VellaFontFixture-Regular.ttf").write_bytes(
        fixture_font(extra_chars="हिन्दी中文")
    )
    monkeypatch.setenv("PDF_FONT_DIRS", str(tmp_path))
    monkeypatch.setattr(pdf_fonts, "_font_roots", lambda: ((0, str(tmp_path)),))
    pdf_fonts.clear_font_cache()
    try:
        output, count = editor.replace_text(
            make_pdf(subset=True, alphabet=False), "TARGET", replacement
        )
    finally:
        pdf_fonts.clear_font_cache()
    with pymupdf.open(stream=output, filetype="pdf") as pdf:
        assert count == 1
        assert replacement in pdf[0].get_text()
        assert any(r[4].startswith("VellaInstalled") for r in pdf[0].get_fonts())


def test_bundled_dejavu_bold_recovers_subset_for_delivery_plan_title(monkeypatch):
    font_path = (
        Path(__file__).parents[1]
        / "app/assets/pdf-fonts/dejavu/DejaVuSans-Bold.ttf"
    )
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_font(fontname="Title", fontfile=str(font_path))
        page.insert_text(
            (60, 90), "Two-Month Delivery Plan", fontname="Title", fontsize=18
        )
        doc.subset_fonts()
        source = doc.tobytes()
    monkeypatch.delenv("PDF_FONT_DIRS", raising=False)
    pdf_fonts.clear_font_cache()
    try:
        output, count = editor.replace_text(
            source, "Two-Month Delivery Plan", "10 Week Delivery Plan"
        )
    finally:
        pdf_fonts.clear_font_cache()
    with pymupdf.open(stream=output, filetype="pdf") as pdf:
        assert count == 1
        assert "10 Week Delivery Plan" in pdf[0].get_text()
        assert "Two-Month Delivery Plan" not in pdf[0].get_text()


def test_bundled_dejavu_bold_preserves_compound_suffix_for_partial_replacement(monkeypatch):
    font_path = Path(__file__).parents[1] / "app/assets/pdf-fonts/dejavu/DejaVuSans-Bold.ttf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_font(fontname="Title", fontfile=str(font_path))
        page.insert_text((60, 90), "Two-Month Delivery Plan", fontname="Title", fontsize=18)
        doc.subset_fonts()
        source = doc.tobytes()
    monkeypatch.delenv("PDF_FONT_DIRS", raising=False)
    pdf_fonts.clear_font_cache()
    try:
        output, count = editor.replace_text(source, "Two", "Three")
    finally:
        pdf_fonts.clear_font_cache()
    with pymupdf.open(stream=output, filetype="pdf") as pdf:
        page = pdf[0]
        assert count == 1
        assert " ".join(page.get_text().split()) == "Three-Month Delivery Plan"
        assert page.search_for("Three-Month")
        assert any(row[4].startswith("VellaOriginal") for row in page.get_fonts())


def _unembedded_named_pdf(base_font):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 90), "Lead TARGET tail.", fontname="helv")
        doc.xref_set_key(page.get_fonts()[0][0], "BaseFont", f"/{base_font}")
        return doc.tobytes()


def test_metric_compatible_fallback_is_explicit_and_reported(tmp_path, monkeypatch):
    (tmp_path / "LiberationSans-Bold.ttf").write_bytes(
        fixture_font(
            family="Liberation Sans",
            style="Bold",
            ps_name="LiberationSans-Bold",
        )
    )
    monkeypatch.setenv("PDF_FONT_DIRS", str(tmp_path))
    monkeypatch.setattr(pdf_fonts, "_font_roots", lambda: ((0, str(tmp_path)),))
    pdf_fonts.clear_font_cache()
    source = _unembedded_named_pdf("Arial-BoldMT")
    try:
        with pytest.raises(editor.PdfEditError, match="no exact installed face"):
            editor.replace_text(source, "TARGET", "UPDATE")
        result = editor.replace_text(
            source, "TARGET", "UPDATE", allow_metric_fallback=True
        )
    finally:
        pdf_fonts.clear_font_cache()
    with pymupdf.open(stream=result.pdf_bytes, filetype="pdf") as pdf:
        assert result.count == 1
        assert "UPDATE" in pdf[0].get_text()
        assert any("metric-compatible LiberationSans-Bold" in warning for warning in result.warnings)


def test_bundled_metric_compatible_face_works_without_system_fonts(monkeypatch):
    monkeypatch.setattr(
        pdf_fonts,
        "_font_roots",
        lambda: ((1, str(pdf_fonts._BUNDLED_FONT_DIR)),),
    )
    pdf_fonts.clear_font_cache()
    try:
        with pytest.raises(editor.PdfEditError, match="no exact installed face"):
            editor.replace_text_batch(
                _unembedded_named_pdf("Arial-BoldMT"),
                [
                    {
                        "search_text": "TARGET",
                        "replacement_text": "UPDATE",
                        "allow_metric_fallback": "true",
                    }
                ],
            )
        result = editor.replace_text(
            _unembedded_named_pdf("Arial-BoldMT"),
            "TARGET",
            "UPDATE",
            allow_metric_fallback=True,
        )
    finally:
        pdf_fonts.clear_font_cache()
    with pymupdf.open(stream=result.pdf_bytes, filetype="pdf") as pdf:
        assert result.count == 1
        assert "UPDATE" in pdf[0].get_text()
        assert any("metric-compatible LiberationSans-Bold" in warning for warning in result.warnings)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Arial-BoldMT", "liberationsansbold"),
        ("TimesNewRomanPS-ItalicMT", "liberationserifitalic"),
        ("CourierNewPS-BoldItalicMT", "liberationmonobolditalic"),
        ("Calibri-Bold", "carlitobold"),
        ("Cambria-Italic", "caladeaitalic"),
        ("CalibriUnknown", None),
        ("ArialNarrow", None),
    ],
)
def test_compatible_mapping_is_allowlisted(source, expected):
    assert pdf_fonts._compatible_alias(pdf_fonts._name(source)) == expected


def test_api_accepts_explicit_metric_fallback_and_returns_warning(tmp_path, monkeypatch):
    (tmp_path / "LiberationSans-Bold.ttf").write_bytes(
        fixture_font(
            family="Liberation Sans",
            style="Bold",
            ps_name="LiberationSans-Bold",
        )
    )
    monkeypatch.setattr(pdf_fonts, "_font_roots", lambda: ((0, str(tmp_path)),))
    pdf_fonts.clear_font_cache()
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/edit/replace-text",
                files={"file": ("arial.pdf", _unembedded_named_pdf("Arial-BoldMT"), "application/pdf")},
                data={
                    "rules": json.dumps(
                        [
                            {
                                "search_text": "TARGET",
                                "replacement_text": "UPDATE",
                                "preserve_style": True,
                                "allow_metric_fallback": True,
                            }
                        ]
                    ),
                    "allow_metric_fallback": "true",
                },
            )
    finally:
        pdf_fonts.clear_font_cache()
    assert response.status_code == 200
    assert "metric-compatible LiberationSans-Bold" in response.headers["X-Collision-Warnings"]


def test_malformed_and_oversized_external_fonts_are_ignored(tmp_path, monkeypatch):
    (tmp_path / "broken.ttf").write_bytes(b"not-a-font")
    (tmp_path / "too-large.ttf").write_bytes(fixture_font() + b"padding")
    monkeypatch.setenv("PDF_FONT_DIRS", str(tmp_path))
    monkeypatch.setattr(pdf_fonts, "_font_roots", lambda: ((0, str(tmp_path)),))
    monkeypatch.setattr(pdf_fonts, "_MAX_FONT_BYTES", 32)
    pdf_fonts.clear_font_cache()
    try:
        with pytest.raises(editor.PdfEditError, match="no exact installed face"):
            editor.replace_text(_unembedded_named_pdf("UnavailableFace"), "TARGET", "UPDATE")
    finally:
        pdf_fonts.clear_font_cache()


def test_ambiguous_external_face_is_rejected(tmp_path, monkeypatch):
    (tmp_path / "one.ttf").write_bytes(fixture_font(width_offset=0))
    (tmp_path / "two.ttf").write_bytes(fixture_font(width_offset=11))
    monkeypatch.setenv("PDF_FONT_DIRS", str(tmp_path))
    monkeypatch.setattr(pdf_fonts, "_font_roots", lambda: ((0, str(tmp_path)),))
    pdf_fonts.clear_font_cache()
    try:
        with pytest.raises(editor.PdfEditError, match="More than one installed font"):
            editor.replace_text(
                _unembedded_named_pdf("VellaFontFixture-Regular"), "TARGET", "UPDATE"
            )
    finally:
        pdf_fonts.clear_font_cache()


def test_selected_span_resolves_same_named_embedded_fonts_by_metrics():
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=300)
        page.insert_font(fontname="First", fontbuffer=fixture_font(width_offset=0))
        page.insert_font(fontname="Second", fontbuffer=fixture_font(width_offset=60))
        page.insert_text(
            (60, 90), "Performance Improvement Plan", fontname="First", fontsize=12
        )
        page.insert_text(
            (60, 140), "Quantization pipeline", fontname="Second", fontsize=12
        )
        original_word = page.search_for("Performance")[0]
        original_next = page.search_for("Improvement")[0]
        original_gap = original_next.x0 - original_word.x1
        source = doc.tobytes()

    output, count = editor.replace_text(source, "Performance", "Per")

    with pymupdf.open(stream=output, filetype="pdf") as pdf:
        page = pdf[0]
        replacement = page.search_for("Per")
        following = page.search_for("Improvement")
        assert count == 1
        assert "Per Improvement Plan" in page.get_text()
        assert "Quantization pipeline" in page.get_text()
        assert len(replacement) == len(following) == 1
        assert following[0].x0 - replacement[0].x1 == pytest.approx(original_gap, abs=0.02)


def test_indistinguishable_same_named_embedded_fonts_remain_rejected():
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=300)
        page.insert_font(fontname="First", fontbuffer=fixture_font(extra_chars="Ω"))
        page.insert_font(fontname="Second", fontbuffer=fixture_font(extra_chars="Ж"))
        page.insert_text(
            (60, 90), "Performance Improvement Plan", fontname="First", fontsize=12
        )
        page.insert_text(
            (60, 140), "Quantization pipeline", fontname="Second", fontsize=12
        )
        source = doc.tobytes()

    with pytest.raises(editor.PdfEditError, match="selected run does not distinguish"):
        editor.replace_text(source, "Performance", "Per")


def test_unembedded_custom_font_is_not_silently_replaced_with_helvetica():
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 90), "Lead TARGET tail.", fontname="helv")
        xref = page.get_fonts()[0][0]
        doc.xref_set_key(xref, "BaseFont", "/UnavailableFace")
        source = doc.tobytes()
    with pytest.raises(editor.PdfEditError, match="not embedded"):
        editor.replace_text(source, "TARGET", "UPDATE")


def test_api_returns_original_font_and_explains_missing_subset_characters():
    with TestClient(app) as client:
        response = client.post(
            "/api/edit/replace-text",
            files={"file": ("embedded.pdf", make_pdf(), "application/pdf")},
            data={"search_text": "TARGET", "replacement_text": "UPDATE"},
        )
        assert response.status_code == 200
        with pymupdf.open(stream=response.content, filetype="pdf") as pdf:
            assert embedded_tables(pdf, "VellaOriginal")
            assert "UPDATE" in pdf[0].get_text()
        response = client.post(
            "/api/edit/replace-text",
            files={
                "file": ("subset.pdf", make_pdf(subset=True, alphabet=False), "application/pdf")
            },
            data={"search_text": "TARGET", "replacement_text": "ZEBRA"},
        )
        assert response.status_code == 422
        assert "original font" in response.json()["detail"]


def test_wrapping_keeps_original_font_for_shifted_paragraphs():
    with pymupdf.open() as doc:
        page = doc.new_page(width=350, height=500)
        page.insert_font(fontname="Embedded", fontbuffer=fixture_font())
        page.insert_text((60, 90), "TARGET", fontname="Embedded", fontsize=16)
        page.insert_text((60, 150), "Following paragraph.", fontname="Embedded", fontsize=13)
        source = doc.tobytes()
    replacement = "UPDATE " * 12
    result, count = editor.replace_text(source, "TARGET", replacement.strip())
    with pymupdf.open(stream=result, filetype="pdf") as pdf:
        assert count == 1
        assert all("Vella" in s["font"] for s in spans(pdf))
        following = next(s for s in spans(pdf) if "Following" in s["text"])
        assert following["origin"][1] > 150


def test_shared_subset_recovers_glyphs_used_on_another_page():
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_font(fontname="Shared", fontbuffer=fixture_font())
        page.insert_text((60, 90), "TARGET", fontname="Shared", fontsize=16)
        second = pdf.new_page()
        second.insert_font(fontname="Shared", fontbuffer=fixture_font())
        second.insert_text((60, 90), "ZEBRA", fontname="Shared", fontsize=16)
        pdf.subset_fonts()
        source = pdf.tobytes()
    output, count = editor.replace_text(source, "TARGET", "ZEBRA", pages=[1])
    with pymupdf.open(stream=output, filetype="pdf") as pdf:
        assert count == 1
        assert "ZEBRA" in pdf[0].get_text()
        assert "TARGET" not in pdf[0].get_text()
        assert "ZEBRA" in pdf[1].get_text()


def test_explicit_style_opt_out_can_use_a_substitute_for_an_unembedded_font():
    import re

    with pymupdf.open(stream=make_pdf(), filetype="pdf") as doc:
        page = doc[0]
        fontxref = page.get_fonts()[0][0]
        descendant = int(re.search(r"\d+", doc.xref_get_key(fontxref, "DescendantFonts")[1])[0])
        descriptor = int(doc.xref_get_key(descendant, "FontDescriptor")[1].split()[0])
        doc.xref_set_key(descriptor, "FontFile2", "null")
        source = doc.tobytes()
    output, count = editor.replace_text(source, "TARGET", "UPDATE", preserve_style=False)
    with pymupdf.open(stream=output, filetype="pdf") as pdf:
        assert count == 1
        assert "UPDATE" in pdf[0].get_text()
        assert next(s for s in spans(pdf) if "UPDATE" in s["text"])["font"] == "Helvetica"
