"""
PDF Content Editor service.
Handles watermarking, pagination/Bates numbering, headers/footers, text replacement, text block insertion, and annotations.
"""

from __future__ import annotations

import re
from itertools import accumulate, takewhile
from typing import Optional

import fitz  # PyMuPDF

from app.services.pdf_fonts import OriginalFontError, OriginalFonts


class PdfEditError(ValueError):
    """The requested edit cannot be made without clipping or corrupting page content."""


def _writing_font(page, text, preferred="helv"):
    import hashlib
    import os
    from pathlib import Path

    if all(ord(c) < 256 or c in "\n\r\t" for c in text):
        return preferred, fitz.Font(preferred)
    paths = [
        os.getenv("PDF_UNICODE_FONT", ""),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/SFNS.ttf",
        "/System/Library/Fonts/Kohinoor.ttc",
    ]
    for path in paths:
        if path and Path(path).is_file():
            font = fitz.Font(fontfile=path)
            if all(c.isspace() or font.has_glyph(ord(c)) for c in text):
                name = "VellaUnicode" + hashlib.sha256(font.buffer).hexdigest()[:8]
                page.insert_font(fontname=name, fontbuffer=font.buffer)
                return name, font
    raise PdfEditError("A font covering these characters is required. Configure PDF_UNICODE_FONT.")


def _preserved_font(fonts, span, text):
    try:
        return fonts.resolve(span, text)
    except OriginalFontError as error:
        raise PdfEditError(str(error)) from error


def _wrapped_lines(text, font, size, width):
    lines = []
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split():
            trial = (line + " " + word).strip()
            if font.text_length(trial, fontsize=size) > width and line:
                lines.append(line)
                line = word
            else:
                line = trial
            if font.text_length(line, fontsize=size) > width:
                raise PdfEditError(
                    "A word is wider than the text area. Choose a wider area or smaller font."
                )
        lines.append(line)
    return lines


def _expand_text_space(page, start, amount, left, right):
    """Move simple text below an expanding line; refuse graphics/table reconstruction."""
    if amount <= 0:
        return
    region = fitz.Rect(left, start, right, page.rect.height - 54)
    if page.get_images() or page.get_drawings():
        raise PdfEditError(
            "This expansion needs layout reconstruction around graphics or tables. Convert to Word for that edit."
        )
    records = []
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0 or not fitz.Rect(block["bbox"]).intersects(region):
            continue
        for line in block.get("lines", []):
            for span in line["spans"]:
                rect = fitz.Rect(span["bbox"])
                if rect.y0 < start or rect.y0 >= page.rect.height - 54:
                    continue
                if rect.y1 + amount > page.rect.height - 54:
                    raise PdfEditError(
                        "The expanded paragraph would overlap the footer. Convert to Word to repaginate this layout."
                    )
                records.append(span)
    fonts = OriginalFonts(page)
    resolved = [_preserved_font(fonts, span, span["text"]) for span in records]
    for span in records:
        page.add_redact_annot(fitz.Rect(span["bbox"]), fill=None)
    if records:
        page.apply_redactions(images=0, graphics=0)
    for font_name, font in fonts.metrics.items():
        page.insert_font(fontname=font_name, fontbuffer=font.buffer)
    for span, (font_name, _) in zip(records, resolved):
        color = span.get("color", 0)
        rgb = ((color >> 16 & 255) / 255, (color >> 8 & 255) / 255, (color & 255) / 255)
        page.insert_text(
            (span["origin"][0], span["origin"][1] + amount),
            span["text"],
            fontname=font_name,
            fontsize=span["size"],
            color=rgb,
        )


def _restore_simple_reading_order(page):
    """Rebuild text order only for plain Base-14 pages; retain original geometry."""
    if page.get_images() or page.get_drawings() or list(page.widgets()) or list(page.annots()):
        return
    spans = [
        span
        for b in page.get_text("dict")["blocks"]
        for line in b.get("lines", [])
        for span in line["spans"]
        if span["text"].strip()
    ]
    permitted = {
        "Helvetica",
        "Helvetica-Bold",
        "Helvetica-Oblique",
        "Helvetica-BoldOblique",
        "Times-Roman",
        "Times-Bold",
        "Times-Italic",
        "Times-BoldItalic",
        "Courier",
        "Courier-Bold",
        "Courier-Oblique",
        "Courier-BoldOblique",
    }
    if not spans or any(span["font"] not in permitted for span in spans):
        return
    page.add_redact_annot(page.rect, fill=None)
    page.apply_redactions(images=0, graphics=0)
    for span in sorted(spans, key=lambda span: (round(span["origin"][1], 1), span["origin"][0])):
        c = span["color"]
        page.insert_text(
            span["origin"],
            span["text"],
            fontsize=span["size"],
            fontname=_map_to_standard_pdf_font(span["font"], span.get("flags", 0)),
            color=((c >> 16 & 255) / 255, (c >> 8 & 255) / 255, (c & 255) / 255),
        )


def hex_to_rgb(hex_str: str) -> tuple[float, float, float]:
    """Converts #RRGGBB or #RGB to (r, g, b) normalized 0.0 to 1.0."""
    clean = hex_str.lstrip("#").strip()
    if len(clean) == 3:
        clean = "".join([c * 2 for c in clean])
    if len(clean) != 6:
        return (0.0, 0.0, 0.0)
    try:
        return (
            int(clean[0:2], 16) / 255.0,
            int(clean[2:4], 16) / 255.0,
            int(clean[4:6], 16) / 255.0,
        )
    except ValueError:
        return (0.0, 0.0, 0.0)


def add_text_watermark(
    pdf_bytes: bytes,
    text: str = "CONFIDENTIAL",
    opacity: float = 0.25,
    font_size: int = 50,
    angle: int = 45,
    color: tuple[float, float, float] = (0.7, 0.2, 0.2),
) -> bytes:
    """
    Applies a semi-transparent diagonal text watermark across every page.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")

    for page in doc:
        rect = page.rect
        center_x = rect.width / 2
        center_y = rect.height / 2
        pt = fitz.Point(center_x - (len(text) * font_size * 0.22), center_y)

        # Use morph for arbitrary rotation angles
        if angle % 90 == 0:
            page.insert_text(
                pt,
                text,
                fontsize=font_size,
                rotate=angle % 360,
                color=color,
                fill_opacity=opacity,
            )
        else:
            page.insert_text(
                pt,
                text,
                fontsize=font_size,
                morph=(pt, fitz.Matrix(angle)),
                color=color,
                fill_opacity=opacity,
            )

    out_bytes = doc.tobytes()
    doc.close()
    return out_bytes


def add_page_numbers(
    pdf_bytes: bytes,
    position: str = "bottom-center",
    format_pattern: str = "Page {page} of {total}",
    pattern: str | None = None,
    font_size: int = 10,
    margin_bottom: int = 30,
) -> bytes:
    """
    Adds dynamic page numbers / Bates numbering to all pages.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(doc)
    pat = pattern if pattern is not None else format_pattern

    for idx, page in enumerate(doc, 1):
        rect = page.rect
        label = pat.format(page=idx, total=total_pages)
        text_len = len(label) * font_size * 0.5

        if position == "bottom-center":
            pt = fitz.Point((rect.width - text_len) / 2, rect.height - margin_bottom)
        elif position == "bottom-right":
            pt = fitz.Point(rect.width - text_len - 40, rect.height - margin_bottom)
        elif position == "top-right":
            pt = fitz.Point(rect.width - text_len - 40, 40)
        else:
            pt = fitz.Point(40, rect.height - margin_bottom)

        page.insert_text(pt, label, fontsize=font_size, color=(0.3, 0.3, 0.3))

    out_bytes = doc.tobytes()
    doc.close()
    return out_bytes


# Keep these limits equal to the ones above clientHeaderFooter in app.js.
RUNNING_TEXT_MARGIN = 40.0
MIN_RUNNING_TEXT_SIZE = 6.0


def _fit_running_text(
    label: str, text: str, page_widths: list[float], font_size: float
) -> list[tuple[float, float]]:
    """
    Returns (left margin, font size) for each page so that the whole line fits.
    Raises PdfEditError if a page would need text smaller than MIN_RUNNING_TEXT_SIZE.
    """
    smallest = min(MIN_RUNNING_TEXT_SIZE, font_size)
    unit_width = fitz.get_text_length(text, fontname="helv", fontsize=1)
    fits = []
    for width in page_widths:
        margin = min(RUNNING_TEXT_MARGIN, width * 0.1)
        fits.append((margin, min(font_size, (width - 2 * margin) / unit_width)))

    tightest = min(range(len(fits)), key=lambda idx: fits[idx][1])
    margin, size = fits[tightest]
    if size < smallest:
        room = page_widths[tightest] - 2 * margin
        used = accumulate(
            fitz.get_text_length(char, fontname="helv", fontsize=smallest) for char in text
        )
        count = sum(1 for _ in takewhile(lambda width: width <= room, used))
        raise PdfEditError(
            f"The {label} is too long to stay readable on page {tightest + 1}. "
            f"Only the first {count} of its {len(text)} characters fit. "
            "Shorten it and try again."
        )
    return fits


def add_header_footer(
    pdf_bytes: bytes,
    header_text: str = "",
    footer_text: str = "",
    font_size: int = 9,
) -> bytes:
    """
    Inserts a running header and footer line across all pages.

    Long text is made smaller where a page is too narrow for it. Raises PdfEditError,
    before changing any page, if it would become too small to read.
    """
    # Each is one line: further lines would run into the page or off its bottom edge.
    header_text, footer_text = (
        re.sub(r"[\r\n\t]+", " ", text).strip() for text in (header_text, footer_text)
    )
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        widths = [page.rect.width for page in doc]
        running_lines = [
            (text, is_footer, _fit_running_text(label, text, widths, font_size))
            for label, text, is_footer in (
                ("header", header_text, False),
                ("footer", footer_text, True),
            )
            if text
        ]
        for idx, page in enumerate(doc):
            for text, is_footer, fits in running_lines:
                margin, size = fits[idx]
                baseline = page.rect.height - 30 if is_footer else 30
                page.insert_text(
                    # page.rect is the page as displayed, insert_text expects it unrotated.
                    fitz.Point(margin, baseline) * page.derotation_matrix,
                    text,
                    fontsize=size,
                    rotate=page.rotation,
                    color=(0.4, 0.4, 0.4),
                )
        return doc.tobytes()


def highlight_search_terms(
    pdf_bytes: bytes,
    terms: list[str],
    color: tuple[float, float, float] = (1.0, 1.0, 0.0),
) -> bytes:
    """
    Finds and adds visual highlight annotations for specified keywords or search terms.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")

    for page in doc:
        for term in terms:
            if not term.strip():
                continue
            quads = page.search_for(term.strip(), quads=True)
            for quad in quads:
                annot = page.add_highlight_annot(quad)
                annot.set_colors(stroke=color)
                annot.update()

    out_bytes = doc.tobytes()
    doc.close()
    return out_bytes


def _extract_page_spans(page: fitz.Page) -> list[dict]:
    """
    Extracts all text spans on a page with their bounding box,
    font, size, color, flags, and typographical baseline origin.
    """
    spans = []
    text_dict = page.get_text("dict")
    for block_index, block in enumerate(text_dict.get("blocks", [])):
        if block.get("type") != 0:
            continue
        for line_index, line in enumerate(block.get("lines", [])):
            for span in line.get("spans", []):
                span_info = dict(span)
                span_info["_line_key"] = (block_index, line_index)
                spans.append(span_info)
    return spans


def _find_matching_span(r: fitz.Rect, spans: list[dict]) -> Optional[dict]:
    """
    Finds the text span on the page that best matches or intersects the target rectangle r.
    """
    if not spans:
        return None
    best_span = None
    max_overlap = -1.0
    for s in spans:
        s_rect = fitz.Rect(s["bbox"])
        intersect = r & s_rect
        if intersect.is_valid and intersect.get_area() > max_overlap:
            max_overlap = intersect.get_area()
            best_span = s

    if best_span is not None and max_overlap > 0:
        return best_span

    # Fallback to closest span by center distance
    min_dist = float("inf")
    c_rx = (r.x0 + r.x1) / 2.0
    c_ry = (r.y0 + r.y1) / 2.0
    for s in spans:
        s_rect = fitz.Rect(s["bbox"])
        c_sx = (s_rect.x0 + s_rect.x1) / 2.0
        c_sy = (s_rect.y0 + s_rect.y1) / 2.0
        dist = (c_rx - c_sx) ** 2 + (c_ry - c_sy) ** 2
        if dist < min_dist:
            min_dist = dist
            best_span = s

    return best_span or spans[0]


def _map_to_standard_pdf_font(font_name: str, flags: int = 0) -> str:
    """
    Maps an arbitrary detected PDF/system font name and style flags
    to the optimal matching standard PDF font variant.
    """
    fn = (font_name or "").lower()
    is_bold = bool(flags & 16) or any(
        k in fn for k in ("bold", "black", "heavy", "medium", "semibold", "bld")
    )
    is_italic = bool(flags & 2) or any(k in fn for k in ("italic", "oblique", "ital", "slanted"))

    if any(k in fn for k in ("courier", "mono", "consolas", "menlo", "code", "fixed")):
        if is_bold and is_italic:
            return "courier-boldoblique"
        if is_bold:
            return "courier-bold"
        if is_italic:
            return "courier-oblique"
        return "courier"

    if any(
        k in fn
        for k in ("times", "serif", "georgia", "cambria", "garamond", "palatino", "minion", "roman")
    ):
        if is_bold and is_italic:
            return "times-bolditalic"
        if is_bold:
            return "times-bold"
        if is_italic:
            return "times-italic"
        return "times-roman"

    if "symbol" in fn:
        return "symb"
    if "dingbat" in fn or "wingding" in fn:
        return "zadb"

    if is_bold and is_italic:
        return "hebi"
    if is_bold:
        return "hebo"
    if is_italic:
        return "heit"
    return "helv"


def _select_target_rect(
    rects: list[fitz.Rect],
    target_rect: Optional[list[float]] = None,
    occurrence: Optional[int] = None,
) -> Optional[fitz.Rect]:
    """
    Selects a single target rectangle from a list of search matches based on
    either an explicit bounding box or a 0-indexed occurrence position.
    """
    if not rects:
        return None

    if target_rect and len(target_rect) == 4:
        target_box = fitz.Rect(target_rect)
        # First priority: find rectangle with greatest valid intersection area
        best_rect = None
        max_overlap = -1.0
        for r in rects:
            intersect = r & target_box
            if intersect.is_valid and intersect.get_area() > max_overlap:
                max_overlap = intersect.get_area()
                best_rect = r
        if best_rect is not None and max_overlap > 0:
            return best_rect

        # Second priority: minimum distance between bounding box centers
        min_dist = float("inf")
        c_target_x = (target_box.x0 + target_box.x1) / 2.0
        c_target_y = (target_box.y0 + target_box.y1) / 2.0
        for r in rects:
            cx = (r.x0 + r.x1) / 2.0
            cy = (r.y0 + r.y1) / 2.0
            dist = (cx - c_target_x) ** 2 + (cy - c_target_y) ** 2
            if dist < min_dist:
                min_dist = dist
                best_rect = r
        return best_rect

    if occurrence is not None and 0 <= occurrence < len(rects):
        return rects[occurrence]

    return rects[0]


def _rect_key(rect: fitz.Rect) -> tuple[float, float, float, float]:
    return tuple(round(value, 3) for value in rect)


def _word_level_targets(
    page: fitz.Page,
    candidate_rects: list[fitz.Rect],
    selected_rects: list[fitz.Rect],
    words: list[tuple],
    search: str,
    replacement: str,
    match_case: bool,
) -> list[dict]:
    """Rebuild punctuation-connected words when only part of the word matched."""
    selected_keys = {_rect_key(rect) for rect in selected_rects}
    consumed: set[tuple[float, float, float, float]] = set()
    targets: list[dict] = []
    flags = 0 if match_case else re.IGNORECASE

    for word in words:
        word_rect = fitz.Rect(word[:4])
        word_text = word[4]
        contained = sorted(
            (
                rect
                for rect in candidate_rects
                if rect.x0 >= word_rect.x0 - 0.5
                and rect.x1 <= word_rect.x1 + 0.5
                and rect.y0 >= word_rect.y0 - 0.5
                and rect.y1 <= word_rect.y1 + 0.5
            ),
            key=lambda rect: rect.x0,
        )
        chosen = {index for index, rect in enumerate(contained) if _rect_key(rect) in selected_keys}
        if not chosen:
            continue

        text_matches = list(re.finditer(re.escape(search), word_text, flags))
        if len(text_matches) != len(contained):
            continue
        if all(
            text_matches[index].start() == 0 and text_matches[index].end() == len(word_text)
            for index in chosen
        ):
            continue

        parts: list[str] = []
        cursor = 0
        for index, match in enumerate(text_matches):
            parts.append(word_text[cursor : match.start()])
            parts.append(replacement if index in chosen else match.group())
            cursor = match.end()
        parts.append(word_text[cursor:])
        targets.append(
            {
                "rect": word_rect,
                "replacement": "".join(parts),
                "count": len(chosen),
            }
        )
        consumed.update(_rect_key(contained[index]) for index in chosen)

    targets.extend(
        {"rect": rect, "replacement": replacement, "count": 1}
        for rect in selected_rects
        if _rect_key(rect) not in consumed
    )
    return targets


class ReplaceResult(tuple):
    def __new__(cls, pdf_bytes: bytes, count: int, warnings: list[str] | None = None):
        inst = super().__new__(cls, (pdf_bytes, count))
        inst.pdf_bytes = pdf_bytes
        inst.count = count
        inst.warnings = warnings or []
        return inst


def _sample_bg_color(page: fitz.Page, rect: fitz.Rect) -> tuple[float, float, float]:
    """
    Samples the underlying background color around a text rect to avoid hardcoded white boxes.
    """
    try:
        sample_rect = fitz.Rect(
            max(0, rect.x0 - 4),
            max(0, rect.y0 - 4),
            min(page.rect.width, rect.x0),
            min(page.rect.height, rect.y0),
        )
        if sample_rect.width > 0 and sample_rect.height > 0:
            pix = page.get_pixmap(clip=sample_rect)
            if pix.width > 0 and pix.height > 0:
                p = pix.pixel(0, 0)
                return (round(p[0] / 255.0, 4), round(p[1] / 255.0, 4), round(p[2] / 255.0, 4))
    except Exception:
        pass
    return (1.0, 1.0, 1.0)


def replace_text_batch(
    pdf_bytes: bytes,
    rules: list[dict],
    fill_bg_color: Optional[tuple[float, float, float]] = None,
    pages: Optional[list[int]] = None,
    preserve_style: bool = True,
    allow_metric_fallback: bool = False,
    cover_box: bool = False,
    match_case: bool = False,
) -> ReplaceResult:
    """
    Applies text search & replace rules on the document.
    Automatically detects and preserves the exact font family, style (bold/italic),
    font size, color, and typographical baseline from the original text being replaced.
    Supports either targeted single-occurrence replacement (single=True with optional
    occurrence index or bounding box rect) or full document/page replacement (single=False).

    Collision & Overflow Prevention:
      - Measures pixel width of replacement vs original text.
      - Shifts remaining words on the same line by the measured width difference,
        preserving the original inter-word spacing.
      - If line passes right margin: shrinks font size (down to 85% limit).
      - If collision persists: records precise collision warning for user review.
      - If cover_box is False (default): applies fill=None to avoid visible white boxes.
      - If cover_box is True: dynamically samples true background color.
      - Single-pass matching guarantees no recursive self-replacement loops.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    total_replaced = 0
    target_pages = set(pages) if pages is not None else set(range(1, len(doc) + 1))
    collision_warnings: list[str] = []

    for rule in rules:
        clean_search = (rule.get("search_text") or rule.get("search") or "").strip()
        if not clean_search:
            continue
        replacement = (
            rule.get("replacement_text") if "replacement_text" in rule else rule.get("replace", "")
        )
        font_size = rule.get("font_size")
        color = rule.get("color")
        font_name_override = rule.get("font_name")
        is_single = bool(rule.get("single", False))
        rule_occ = rule.get("occurrence")
        rule_rect = rule.get("rect")
        rule_page = rule.get("page_num") or rule.get("page")
        rule_preserve_style = bool(rule.get("preserve_style", preserve_style))
        rule_allow_metric_fallback = (
            rule.get("allow_metric_fallback", allow_metric_fallback) is True
        )
        override_color = bool(rule.get("override_color", False))
        override_size = bool(rule.get("override_size", False))
        rule_cover_box = bool(rule.get("cover_box", cover_box))
        rule_match_case = bool(rule.get("match_case", match_case))

        rule_target_pages = target_pages
        if rule_page is not None and 1 <= rule_page <= len(doc):
            rule_target_pages = {rule_page}

        for idx, page in enumerate(doc, 1):
            if idx not in rule_target_pages:
                continue

            # Single-pass candidate extraction
            all_rects = page.search_for(clean_search)
            if not all_rects:
                continue

            if rule_match_case:
                # Filter to matches with exact casing
                rects = []
                for r in all_rects:
                    extracted = page.get_text("text", clip=r).strip()
                    if extracted == clean_search or clean_search in extracted:
                        rects.append(r)
            else:
                rects = all_rects

            if not rects:
                continue

            if is_single:
                target_r = _select_target_rect(rects, target_rect=rule_rect, occurrence=rule_occ)
                rects_to_process = [target_r] if target_r else []
            else:
                rects_to_process = rects

            if not rects_to_process:
                continue

            # Extract page structure and word blocks BEFORE modifying page
            spans = _extract_page_spans(page)
            fonts = OriginalFonts(page, allow_metric_fallback=rule_allow_metric_fallback)
            page_words = page.get_text("words")
            max_allowed_x = page.rect.width - 36.0  # 0.5 in right margin

            targets = _word_level_targets(
                page,
                rects,
                rects_to_process,
                page_words,
                clean_search,
                replacement,
                rule_match_case,
            )

            # Sort targets by vertical position then horizontal
            sorted_targets = sorted(
                targets,
                key=lambda target: (round(target["rect"].y0, 1), target["rect"].x0),
            )

            # 1. Compute fonts, colors, and line deltas for all targets on this page
            match_data: list[dict] = []
            for target in sorted_targets:
                r = target["rect"]
                target_replacement = target["replacement"]
                best_span = _find_matching_span(r, spans) if spans else None
                if best_span and rule_preserve_style:
                    final_font, measured_font = _preserved_font(
                        fonts, best_span, target_replacement
                    )
                elif best_span and not font_name_override:
                    final_font = _map_to_standard_pdf_font(
                        best_span.get("font", ""), best_span.get("flags", 0)
                    )
                elif font_name_override:
                    final_font = _map_to_standard_pdf_font(font_name_override)
                else:
                    final_font = "helv"

                if override_size and font_size is not None and font_size > 0:
                    final_fs = float(font_size)
                elif (
                    best_span
                    and best_span.get("size")
                    and (rule_preserve_style or font_size is None or font_size <= 0)
                ):
                    final_fs = float(best_span["size"])
                elif font_size is not None and font_size > 0:
                    final_fs = float(font_size)
                else:
                    final_fs = max(8.0, r.height * 0.85)

                if override_color and color is not None:
                    final_color = color
                elif (
                    best_span
                    and (rule_preserve_style or color is None)
                    and best_span.get("color") is not None
                ):
                    c_int = best_span["color"]
                    final_color = (
                        round(((c_int >> 16) & 255) / 255.0, 4),
                        round(((c_int >> 8) & 255) / 255.0, 4),
                        round((c_int & 255) / 255.0, 4),
                    )
                elif color is not None:
                    final_color = color
                else:
                    final_color = (0.0, 0.0, 0.0)

                origin = best_span.get("origin") if best_span else None
                if origin and (r.y0 - 2.0 <= origin[1] <= r.y1 + 4.0):
                    origin_y = origin[1]
                else:
                    origin_y = r.y1 - (r.height * 0.15)
                line_key = (
                    best_span["_line_key"]
                    if best_span and "_line_key" in best_span
                    else ("baseline", round(origin_y, 1))
                )

                if not (best_span and rule_preserve_style):
                    final_font, measured_font = _writing_font(page, target_replacement, final_font)
                fonts.metrics[final_font] = measured_font
                w_orig = r.width
                w_new = (
                    measured_font.text_length(target_replacement, fontsize=final_fs)
                    if target_replacement
                    else 0.0
                )

                flow_lines = []
                if r.x0 + w_new > max_allowed_x and target_replacement:
                    same_line_has_other_words = any(
                        not r.intersects(fitz.Rect(word[:4]))
                        and (
                            (word_span := _find_matching_span(fitz.Rect(word[:4]), spans))
                            is not None
                        )
                        and word_span.get("_line_key") == line_key
                        for word in page_words
                    )
                    if not same_line_has_other_words:
                        flow_lines = _wrapped_lines(
                            target_replacement,
                            measured_font,
                            final_fs,
                            max_allowed_x - r.x0,
                        )
                        _expand_text_space(
                            page,
                            r.y1,
                            (len(flow_lines) - 1) * final_fs * 1.35,
                            r.x0,
                            max_allowed_x,
                        )
                        w_new = r.width

                delta = w_new - w_orig
                fill_col = (
                    (fill_bg_color if fill_bg_color is not None else _sample_bg_color(page, r))
                    if rule_cover_box
                    else None
                )

                match_data.append(
                    {
                        "rect": r,
                        "delta": delta,
                        "font": final_font,
                        "fs": final_fs,
                        "color": final_color,
                        "origin_y": origin_y,
                        "line_key": line_key,
                        "fill": fill_col,
                        "w_new": w_new,
                        "flow_lines": flow_lines,
                        "replacement": target_replacement,
                        "count": target["count"],
                    }
                )

            redactions: list[tuple[fitz.Rect, Optional[tuple[float, float, float]]]] = []
            insertions: list[
                tuple[
                    fitz.Point,
                    str,
                    str,
                    float,
                    tuple[float, float, float],
                    float,
                    object,
                ]
            ] = []

            # 2. Schedule redaction and replacement for each target
            for m in match_data:
                r = m["rect"]
                # Cumulative shift from preceding matches on the same typographical line
                shift = sum(
                    prev["delta"]
                    for prev in match_data
                    if (prev["line_key"] == m["line_key"]) and prev["rect"].x1 <= r.x0 + 2.0
                )
                redactions.append((r, m["fill"]))
                total_replaced += m["count"]
                if m["flow_lines"]:
                    continue
                if m["replacement"]:
                    insert_pt = fitz.Point(r.x0 + shift, m["origin_y"])
                    insertions.append(
                        (
                            insert_pt,
                            m["replacement"],
                            m["font"],
                            m["fs"],
                            m["color"],
                            m["w_new"],
                            m["line_key"],
                        )
                    )

            # 3. Schedule shift for non-matching subsequent words on the same line
            for w in page_words:
                w_rect = fitz.Rect(w[:4])
                if any(m["rect"].intersects(w_rect) for m in match_data):
                    continue

                w_s = _find_matching_span(w_rect, spans) if spans else None
                w_origin_y = w_s.get("origin", [0, w[3] - 2.0])[1] if w_s else (w[3] - 2.0)
                w_line_key = (
                    w_s["_line_key"]
                    if w_s and "_line_key" in w_s
                    else ("baseline", round(w_origin_y, 1))
                )

                shift = sum(
                    prev["delta"]
                    for prev in match_data
                    if (prev["line_key"] == w_line_key) and prev["rect"].x1 <= w[0] + 2.0
                )
                if abs(shift) > 0.5:
                    if w_s and rule_preserve_style:
                        w_font, w_measured_font = _preserved_font(fonts, w_s, w[4])
                    else:
                        preferred = (
                            _map_to_standard_pdf_font(w_s.get("font", ""), w_s.get("flags", 0))
                            if w_s
                            else "helv"
                        )
                        w_font, w_measured_font = _writing_font(page, w[4], preferred)
                    fonts.metrics[w_font] = w_measured_font
                    w_fs = float(w_s.get("size", 12.0)) if w_s else 12.0
                    w_c_int = w_s.get("color", 0) if w_s else 0
                    w_color = (
                        round(((w_c_int >> 16) & 255) / 255.0, 4),
                        round(((w_c_int >> 8) & 255) / 255.0, 4),
                        round((w_c_int & 255) / 255.0, 4),
                    )
                    w_fill = (
                        (
                            fill_bg_color
                            if fill_bg_color is not None
                            else _sample_bg_color(page, w_rect)
                        )
                        if rule_cover_box
                        else None
                    )

                    redactions.append((w_rect, w_fill))
                    insert_pt = fitz.Point(w[0] + shift, w_origin_y)
                    insertions.append(
                        (
                            insert_pt,
                            w[4],
                            w_font,
                            w_fs,
                            w_color,
                            w_rect.width,
                            w_line_key,
                        )
                    )

            # Apply redactions once to cleanly erase original glyphs
            for r, fill_col in redactions:
                page.add_redact_annot(r, fill=fill_col)
            page.apply_redactions()
            for font_name, font in fonts.metrics.items():
                page.insert_font(fontname=font_name, fontbuffer=font.buffer)

            for m in match_data:
                for line_no, line_text in enumerate(m["flow_lines"]):
                    page.insert_text(
                        (m["rect"].x0, m["origin_y"] + line_no * m["fs"] * 1.35),
                        line_text,
                        fontname=m["font"],
                        fontsize=m["fs"],
                        color=m["color"],
                    )

            # Sort insertions in natural reading order (top-to-bottom, left-to-right)
            insertions.sort(key=lambda item: (round(item[0].y, 1), item[0].x))

            # Keep each extracted PDF line inside the right margin. Horizontal morphing
            # preserves font family, vertical font size, color, and baseline.
            fit_plan: dict[int, tuple[fitz.Point, fitz.Matrix]] = {}
            grouped_insertions: dict[object, list[tuple[int, tuple]]] = {}
            for insertion_index, item in enumerate(insertions):
                grouped_insertions.setdefault(item[6], []).append((insertion_index, item))

            for line_items in grouped_insertions.values():
                anchor_x = min(item[0].x for _, item in line_items)
                right_x = max(item[0].x + item[5] for _, item in line_items)
                if right_x <= max_allowed_x + 1:
                    continue

                used_width = right_x - anchor_x
                available_width = max_allowed_x - anchor_x
                horizontal_scale = available_width / used_width if used_width > 0 else 1.0
                # Permit normal measurement rounding at the documented 70% limit.
                if horizontal_scale < 0.695:
                    raise PdfEditError(
                        "The replacement cannot fit without excessive text compression. "
                        "Use a complete-line replacement or convert to Word."
                    )

                fixed_point = fitz.Point(anchor_x, line_items[0][1][0].y)
                morph = (fixed_point, fitz.Matrix(horizontal_scale, 1.0))
                for insertion_index, _ in line_items:
                    fit_plan[insertion_index] = morph
                collision_warnings.append(
                    f"Page {idx}: condensed an expanded line to "
                    f"{horizontal_scale:.0%} width to preserve the right margin."
                )

            for insertion_index, insertion in enumerate(insertions):
                pt, text_to_insert, f_font, f_size, f_col, _w_len, _line_key = insertion
                page.insert_text(
                    pt,
                    text_to_insert,
                    fontname=f_font,
                    fontsize=f_size,
                    color=f_col,
                    morph=fit_plan.get(insertion_index),
                )
            for warning in fonts.warnings:
                page_warning = f"Page {idx}: {warning}"
                if page_warning not in collision_warnings:
                    collision_warnings.append(page_warning)
            if not fit_plan:
                _restore_simple_reading_order(page)

            if is_single:
                break

    out_bytes = doc.tobytes(deflate=True, garbage=4)
    doc.close()
    return ReplaceResult(out_bytes, total_replaced, collision_warnings)


def replace_text(
    pdf_bytes: bytes,
    search_text: str,
    replacement_text: str,
    font_size: Optional[int] = None,
    color: Optional[tuple[float, float, float]] = None,
    fill_bg_color: Optional[tuple[float, float, float]] = None,
    pages: Optional[list[int]] = None,
    single: bool = False,
    occurrence: Optional[int] = None,
    rect: Optional[list[float]] = None,
    page_num: Optional[int] = None,
    preserve_style: bool = True,
    allow_metric_fallback: bool = False,
    override_color: bool = False,
    override_size: bool = False,
    cover_box: bool = False,
    match_case: bool = False,
) -> ReplaceResult:
    """
    Finds occurrences of search_text, whites out the existing text glyphs,
    and inserts the replacement_text at the matching positions.
    When single=True, replaces only one target occurrence (specified by rect or occurrence index).
    When single=False, replaces all occurrences.
    Preserves exact original font family, bold/italic style, font size, color and baseline.
    Returns ReplaceResult (modified_pdf_bytes, replacement_count) with .warnings.
    """
    return replace_text_batch(
        pdf_bytes=pdf_bytes,
        rules=[
            {
                "search_text": search_text,
                "replacement_text": replacement_text,
                "font_size": font_size,
                "color": color,
                "single": single,
                "occurrence": occurrence,
                "rect": rect,
                "page_num": page_num,
                "preserve_style": preserve_style,
                "allow_metric_fallback": allow_metric_fallback,
                "override_color": override_color,
                "override_size": override_size,
                "cover_box": cover_box,
                "match_case": match_case,
            }
        ],
        fill_bg_color=fill_bg_color,
        pages=pages,
        preserve_style=preserve_style,
        allow_metric_fallback=allow_metric_fallback,
        cover_box=cover_box,
        match_case=match_case,
    )


def insert_text_block(
    pdf_bytes: bytes,
    page_num: int,
    text: str,
    x: float,
    y: float,
    font_size: int = 12,
    color: tuple[float, float, float] = (0.0, 0.0, 0.0),
    bg_fill_color: Optional[tuple[float, float, float]] = None,
) -> bytes:
    """
    Inserts a custom text block at a specified (x, y) coordinate on page_num (1-indexed).
    Optionally draws a clean background fill rectangle behind the text.
    """
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        if not 1 <= page_num <= len(doc) or font_size <= 0:
            raise PdfEditError("Choose an existing page and a positive font size.")
        page = doc[page_num - 1]
        if not 0 <= x < page.rect.width - 36 or not 0 <= y <= page.rect.height:
            raise PdfEditError("Choose a text position inside the page margins.")
        font_name, font = _writing_font(page, text)
        lines = _wrapped_lines(text, font, font_size, page.rect.width - 36 - x)
        index, baseline = page_num - 1, max(font_size, y)
        for line in lines:
            page = doc[index]
            if baseline + font_size * 0.3 > page.rect.height - 36:
                index += 1
                if index == len(doc):
                    doc.new_page(width=page.rect.width, height=page.rect.height)
                page = doc[index]
                baseline = 54
            font_name, line_font = _writing_font(page, line)
            if bg_fill_color is not None:
                text_width = line_font.text_length(line, fontsize=font_size)
                box = fitz.Rect(
                    max(0, x - 2),
                    max(0, baseline - font_size * 1.1 - 2),
                    min(page.rect.width, x + text_width + 2),
                    min(page.rect.height, baseline + font_size * 0.3 + 2),
                )
                page.draw_rect(box, color=bg_fill_color, fill=bg_fill_color)
            page.insert_text(
                (x, baseline), line, fontname=font_name, fontsize=font_size, color=color
            )
            baseline += font_size * 1.35
        doc.subset_fonts()
        return doc.tobytes(deflate=True, garbage=4)


def whiteout_area(
    pdf_bytes: bytes,
    page_num: int,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    fill_color: tuple[float, float, float] = (1.0, 1.0, 1.0),
) -> bytes:
    """
    Whites out / erases a rectangular area [x0, y0, x1, y1] on page_num.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    if 1 <= page_num <= len(doc):
        page = doc[page_num - 1]
        r = fitz.Rect(x0, y0, x1, y1)
        page.add_redact_annot(r, fill=fill_color)
        page.apply_redactions()

    out_bytes = doc.tobytes(deflate=True, garbage=4)
    doc.close()
    return out_bytes
