"""Extract readable, page-scoped evidence from a PDF text layer."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Any

import pymupdf as fitz

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")
_ABBREVIATION = re.compile(r"\b(?:Dr|Mr|Mrs|Ms|Prof|No|Fig|vs|etc)\.$|\b[A-Z]\.$")
_SENTENCE_END = re.compile(r"""[.?!]['"’”)]*$""")
_FIELD = re.compile(r"^[\w][\w &()/.-]{0,65}:\s")
_FAQ = re.compile(r"^(?:Q:|Question:)\s+", re.IGNORECASE)
_EXAMPLE_HEADING = re.compile(
    r"^(?:(?:training|worked|illustrative|hypothetical)\s+examples?(?:\s+only)?|"
    r"sample (?:questions?|answers?|scenarios?|(?:coding )?exercises?)|examples?)(?:\s*:|\s*$)",
    re.IGNORECASE,
)
_CLOSING_SINGLE_QUOTE = re.compile(r"(?<=[.!?])['’]")
_OPENING_SINGLE_QUOTE = re.compile(r"(?:^|[\s(])['‘](?=\w)")


@dataclass(frozen=True, slots=True)
class TableCell:
    header: str
    text: str
    header_rect: tuple[float, float, float, float]
    rect: tuple[float, float, float, float]


@dataclass(frozen=True, slots=True)
class Passage:
    page: int
    text: str
    heading: str = ""
    cells: tuple[TableCell, ...] = ()
    top: float = 0
    heading_size: float = 0

    @property
    def in_example(self) -> bool:
        return bool(_EXAMPLE_HEADING.match(self.heading))

    @property
    def complete(self) -> bool:
        if self.cells:
            return True
        return bool(
            _SENTENCE_END.search(self.text)
            and self.text.count('"') % 2 == 0
            and self.text.count("“") == self.text.count("”")
            and len(_CLOSING_SINGLE_QUOTE.findall(self.text))
            <= len(_OPENING_SINGLE_QUOTE.findall(self.text))
        )


@dataclass(frozen=True, slots=True)
class _Line:
    text: str
    rect: fitz.Rect
    size: float


def normalize(text: str) -> str:
    return " ".join(_CONTROL_CHARACTERS.sub("", text).split())


def _midpoint(rect: fitz.Rect) -> fitz.Point:
    return fitz.Point((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)


def _hidden_regions(spans: list[dict], paths: list[dict]) -> list[fitz.Rect]:
    opaque_rectangles = []
    clips: list[tuple[int, fitz.Rect]] = []
    for path in paths:
        level = path.get("level", 0)
        clips = [(depth, rect) for depth, rect in clips if depth < level]
        if path["type"] == "clip":
            clips.append((level, fitz.Rect(path["scissor"])))
            continue
        if path["type"] not in {"f", "fs"} or path["fill_opacity"] != 1:
            continue
        for item in path["items"]:
            if item[0] != "re":
                continue
            rectangle = fitz.Rect(item[1])
            for _, clip in clips:
                rectangle &= clip
            if not rectangle.is_empty:
                opaque_rectangles.append((path["seqno"], rectangle))
    hidden = []
    for span in spans:
        box = fitz.Rect(span["bbox"])
        invisible = span["type"] == 3 or span["opacity"] <= 0
        covers = [
            rectangle
            for sequence, rectangle in opaque_rectangles
            if sequence > span["seqno"] and rectangle.intersects(box)
        ]
        if not invisible and not covers:
            continue
        # One trace span can cover many lines. Never suppress its whole bounding box
        # because an opaque callout intersects only a small part of it.
        for char in span["chars"]:
            glyph = fitz.Rect(char[3])
            if invisible or any(rectangle.intersects(glyph) for rectangle in covers):
                hidden.append(glyph)
    return hidden


def _simple_lines(page: fitz.Page, spans: list[dict]) -> list[_Line] | None:
    if not spans or any(span["dir"] != (1, 0) or span["type"] != 0 for span in spans):
        return None
    flags = fitz.TEXTFLAGS_BLOCKS & ~fitz.TEXT_PRESERVE_IMAGES
    blocks = page.get_text("blocks", flags=flags)
    if len(blocks) != len(spans):
        return None
    lines = []
    for block, span in zip(blocks, spans, strict=True):
        rect = fitz.Rect(block[:4])
        trace_box = fitz.Rect(span["bbox"])
        text = block[4].strip()
        value = normalize(text)
        if (
            not text
            or "\n" in text
            or abs(rect.x0 - trace_box.x0) > 0.5
            or abs(rect.x1 - trace_box.x1) > 0.5
            or not rect.contains(_midpoint(trace_box))
        ):
            return None
        try:
            trace_text = normalize("".join(chr(char[0]) for char in span["chars"]))
        except ValueError:
            return None
        if value != trace_text:
            return None
        lines.append(_Line(value, rect, span["size"]))
    return lines  # Preserve PDF block order; sorting rows interleaves multi-column paragraphs.


def _lines(page: fitz.Page, hidden: list[fitz.Rect], table_regions: list[fitz.Rect]) -> list[_Line]:
    lines = []
    flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
    for block in page.get_text("dict", flags=flags)["blocks"]:
        for line in block.get("lines", ()):
            rect = fitz.Rect(line["bbox"])
            if any(region.intersects(rect) for region in hidden) or any(
                region.contains(_midpoint(rect)) for region in table_regions
            ):
                continue
            spans = line["spans"]
            value = normalize("".join(span["text"] for span in spans))
            if value:
                lines.append(_Line(value, rect, max(span["size"] for span in spans)))
    return lines  # Preserve PDF block order; sorting rows interleaves multi-column paragraphs.


def _sentences(paragraph: str) -> list[str]:
    sentences: list[str] = []
    start = 0
    for boundary in _SENTENCE_BREAK.finditer(paragraph):
        prefix = paragraph[start : boundary.start()]
        if not _ABBREVIATION.search(prefix):
            sentences.append(prefix)
            start = boundary.end()
    return [*sentences, paragraph[start:]]


def _text_passages(page_number: int, lines: list[_Line]) -> list[Passage]:
    if not lines:
        return []
    body_size = Counter(round(line.size, 1) for line in lines).most_common(1)[0][0]
    heading = ""
    heading_size = 0.0
    paragraph: list[_Line] = []
    passages: list[Passage] = []

    def flush() -> None:
        if paragraph:
            text = " ".join(line.text for line in paragraph)
            units = _sentences(text)
            if _FAQ.match(heading):
                complete = " ".join(unit for unit in units if _SENTENCE_END.search(unit))
                units = [complete] if complete else []
            passages.extend(
                Passage(
                    page_number, unit, heading, top=paragraph[0].rect.y0, heading_size=heading_size
                )
                for unit in units
                if unit
            )
            paragraph.clear()

    for line in lines:
        is_heading = (
            (line.size >= body_size + 1 and len(line.text) <= 105)
            or bool(_FAQ.match(line.text))
            or bool(_EXAMPLE_HEADING.fullmatch(line.text))
        )
        if is_heading:
            flush()
            heading = line.text
            heading_size = line.size
            # Preserve readable standalone headings as direct answer candidates.
            if not _FAQ.match(heading):
                passages.append(
                    Passage(
                        page_number, line.text, heading, top=line.rect.y0, heading_size=heading_size
                    )
                )
            continue
        if paragraph:
            previous = paragraph[-1]
            gap = line.rect.y0 - previous.rect.y0
            aligned = abs(previous.rect.x0 - line.rect.x0) <= 4
            if (
                not aligned
                or not 0 < gap <= 1.72 * line.size
                or _FIELD.match(line.text)
                or line.text.startswith(("•", "✓"))
            ):
                flush()
        paragraph.append(line)
    flush()
    return passages


def _stacked_rows(paths: list[dict]) -> Iterator[tuple[fitz.Rect, int]]:
    rows_by_width: dict[tuple[float, float], list[fitz.Rect]] = defaultdict(list)
    for path in paths:
        items = path["items"]
        if len(items) != 1 or items[0][0] != "re":
            continue
        rect = items[0][1]
        if rect.height > 0 and rect.width >= 4 * rect.height:
            key = round(rect.x0, 1), round(rect.x1, 1)
            rows_by_width[key].append(rect)
    for rows in rows_by_width.values():
        chain: list[fitz.Rect] = []
        for row in sorted(rows, key=lambda rect: rect.y0):
            if chain and abs(chain[-1].y1 - row.y0) > 0.5:
                if len(chain) >= 3:
                    yield chain[0] | chain[-1], len(chain)
                chain.clear()
            chain.append(row)
        if len(chain) >= 3:
            yield chain[0] | chain[-1], len(chain)


def _find_tables(page: fitz.Page, paths: list[dict]) -> Iterator[Any]:
    horizontal = vertical = 0
    for path in paths:
        for item in path["items"]:
            if item[0] == "l":
                a, b = item[1:3]
                horizontal += int(abs(a.y - b.y) < 1 and abs(a.x - b.x) > 40)
                vertical += int(abs(a.x - b.x) < 1 and abs(a.y - b.y) > 15)
            elif item[0] == "re" and path["type"] in {"s", "fs"}:
                horizontal += 2
                vertical += 2
    # Avoid costly character-grid construction on prose-only pages.
    ruled = page.find_tables(paths=paths).tables if horizontal >= 3 and vertical >= 2 else []
    yield from ruled
    for rect, row_count in _stacked_rows(paths):
        if any(fitz.Rect(table.bbox).intersects(rect) for table in ruled):
            continue
        clip = rect + (-1, -1, 1, 1)
        for table in page.find_tables(
            paths=paths, clip=clip, strategy="text", min_words_vertical=row_count
        ).tables:
            nonempty_rows = [row for row in table.extract() if any(row)]
            if len(nonempty_rows) == row_count and all(
                len(row) >= 2 and all(row) for row in nonempty_rows
            ):
                yield table


def _table_passages(
    page: fitz.Page, hidden: list[fitz.Rect], paths: list[dict]
) -> tuple[list[Passage], list[fitz.Rect]]:
    # Ruled tables need drawing paths. Avoid the table detector on plain-text pages.
    if not paths:
        return [], []
    passages = []
    regions = []
    for table in _find_tables(page, paths):
        regions.append(fitz.Rect(table.bbox))
        headers = [normalize(name or "") for name in table.header.names]
        if (
            not all(headers)
            or len(headers) != len(set(headers))
            or len(headers) != len(table.header.cells)
            or any(cell is None for cell in table.header.cells)
        ):
            continue
        for index, (row, values) in enumerate(zip(table.rows, table.extract(), strict=True)):
            if index == 0 and not table.header.external:
                continue
            if len(values) != len(headers):
                continue
            cells = []
            for header, value, header_box, cell_box in zip(
                headers, values, table.header.cells, row.cells, strict=True
            ):
                if cell_box is None or not value or not normalize(value):
                    continue
                if any(
                    hidden_box.intersects(fitz.Rect(box))
                    for hidden_box in hidden
                    for box in (header_box, cell_box)
                ):
                    continue
                cells.append(
                    TableCell(header, normalize(value), tuple(header_box), tuple(cell_box))
                )
            if cells:
                text = " | ".join(f"{cell.header}: {cell.text}" for cell in cells)
                passages.append(
                    Passage(page.number + 1, text, cells=tuple(cells), top=table.bbox[1])
                )
    return passages, regions


def page_passages(page: fitz.Page) -> list[Passage]:
    paths = page.get_drawings(extended=True)
    spans = page.get_texttrace()
    hidden = _hidden_regions(spans, paths)
    if not paths and not hidden and (lines := _simple_lines(page, spans)) is not None:
        return _text_passages(page.number + 1, lines)
    drawings = [path for path in paths if path["type"] in {"f", "s", "fs"}]
    tables, table_regions = _table_passages(page, hidden, drawings)
    text = _text_passages(page.number + 1, _lines(page, hidden, table_regions))
    headings = [passage for passage in text if passage.text == passage.heading]
    for index, table in enumerate(tables):
        heading = next((item.text for item in reversed(headings) if item.top < table.top), "")
        tables[index] = replace(table, heading=heading)
    return text + tables


def summary_passages(page: fitz.Page, base: Sequence[Passage]) -> list[Passage]:
    """Keep connected sentences in the original block and omit worked examples."""
    hidden = _hidden_regions(page.get_texttrace(), page.get_drawings(extended=True))
    lines = _lines(page, hidden, [])
    example_ranges: list[tuple[float, float]] = []
    for index, line in enumerate(lines):
        if _EXAMPLE_HEADING.match(line.text):
            end = next(
                (
                    next_line.rect.y0
                    for next_line in lines[index + 1 :]
                    if next_line.size >= line.size
                ),
                float("inf"),
            )
            example_ranges.append((line.rect.y0, end))

    def within_example(y: float) -> bool:
        return any(start - 0.1 <= y < end for start, end in example_ranges)

    passages: list[Passage] = [p for p in base if not within_example(p.top)]
    flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
    for block in page.get_text("dict", flags=flags)["blocks"]:
        groups: list[list[tuple[str, float]]] = [[]]
        for raw_line in block.get("lines", ()):
            rect = fitz.Rect(raw_line["bbox"])
            if within_example(rect.y0) or any(rect.intersects(region) for region in hidden):
                if groups[-1]:
                    groups.append([])
                continue
            text = "".join(span["text"] for span in raw_line["spans"])
            if normalize(text):
                groups[-1].append((text, rect.y0))
        # Keep source-contiguous groups separate across covered/invisible lines.
        for group in groups:
            if not group:
                continue
            block_lines = [normalize(text) for text, _ in group]
            value = " ".join(block_lines)
            y0 = group[0][1]
            if len(block_lines) == 1 and 4 <= len(value.split()) <= 15:
                if re.match(r"\s*(?:[\x13\x17•✓]|\d+[.)]\s)", group[0][0]):
                    passages.append(Passage(page.number + 1, value, value, top=y0))
            if len(block_lines) > 1 and len(value.split()) >= 10:
                heading = (
                    block_lines[0]
                    if len(block_lines[0]) <= 75 and len(block_lines[0].split()) < 8
                    else ""
                )
                passages.extend(
                    Passage(page.number + 1, sentence, heading, top=y0)
                    for sentence in _sentences(value)
                    if 30 <= len(sentence) <= 650
                )
    return passages


def verify_passage(
    pdf: fitz.Document,
    passage: Passage,
    verified_pages: dict[int, str],
    text_pages: dict[int, Any] | None = None,
) -> bool:
    page = pdf[passage.page - 1]
    if passage.cells:
        if text_pages is not None:
            if passage.page not in text_pages:
                text_pages[passage.page] = page.get_textpage()
            textpage = text_pages[passage.page]
            return all(
                normalize(textpage.extractTextbox(fitz.Rect(cell.header_rect))) == cell.header
                and normalize(textpage.extractTextbox(fitz.Rect(cell.rect))) == cell.text
                for cell in passage.cells
            )
        return all(
            normalize(page.get_text("text", clip=fitz.Rect(cell.header_rect))) == cell.header
            and normalize(page.get_text("text", clip=fitz.Rect(cell.rect))) == cell.text
            for cell in passage.cells
        )
    if passage.page not in verified_pages:
        verified_pages[passage.page] = normalize(page.get_text("text"))
    return passage.text in verified_pages[passage.page]
