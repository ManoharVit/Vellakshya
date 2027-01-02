"""Running headers and footers must fit every page, or be refused before anything changes."""

import fitz
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import editor

WIDE = "W" * 100
# Width and height as displayed, rotation, and whether the page has a crop box.
PAGES = [
    (612, 792, 0, False),
    (792, 612, 0, False),
    (1191, 842, 0, False),
    (420, 595, 0, False),
    (792, 612, 90, False),
    (612, 792, 180, False),
    (612, 792, 270, False),
    (500, 400, 0, True),
    (500, 400, 90, True),
]
LARGE_PAGES = [(792, 612, 0, False), (1191, 842, 0, False), (792, 612, 90, False)]


def make_pdf(pages):
    with fitz.open() as doc:
        for width, height, rotation, cropped in pages:
            if rotation in (90, 270):
                width, height = height, width
            pad = 60 if cropped else 0
            page = doc.new_page(width=width + 2 * pad, height=height + 2 * pad)
            if cropped:
                page.set_cropbox(fitz.Rect(pad, pad, pad + width, pad + height))
            page.set_rotation(rotation)
        return doc.tobytes()


def displayed_lines(page):
    """Each text line with its font size, its box as displayed and its reading direction."""
    for block in page.get_text("dict", clip=fitz.INFINITE_RECT())["blocks"]:
        for line in block.get("lines", []):
            text = "".join(span["text"] for span in line["spans"])
            box = fitz.Rect(line["bbox"]) * page.rotation_matrix
            across = fitz.Point(line["dir"]) * fitz.Matrix(page.rotation)
            yield text, line["spans"][0]["size"], box, across


@pytest.mark.parametrize(
    ("pages", "text"),
    [
        (PAGES, "Draft"),
        (PAGES, "Quarterly report for the whole department, 2027"),
        (LARGE_PAGES, WIDE),
    ],
)
def test_complete_header_and_footer_are_visible_on_every_page(pages, text):
    header, footer = f"{text}", f"{text[:-1]}."
    output = editor.add_header_footer(make_pdf(pages), header_text=header, footer_text=footer)

    with fitz.open(stream=output, filetype="pdf") as doc:
        assert len(doc) == len(pages)
        for page, (width, height, *_rest) in zip(doc, pages):
            assert (page.rect.width, page.rect.height) == (width, height)
            lines = {line[0]: line[1:] for line in displayed_lines(page)}
            assert set(lines) == {header, footer}
            for size, box, across in lines.values():
                assert editor.MIN_RUNNING_TEXT_SIZE <= size <= 9
                assert box in page.rect
                assert across.x == pytest.approx(1)
            assert lines[header][1].y1 < 50
            assert lines[footer][1].y0 > height - 50


def test_only_narrow_pages_get_smaller_text():
    text = "W" * 70
    output = editor.add_header_footer(make_pdf([(612, 792, 0, False), (1191, 842, 0, False)]), text)
    with fitz.open(stream=output, filetype="pdf") as doc:
        (narrow,), (wide,) = (list(displayed_lines(page)) for page in doc)
    assert narrow[0] == wide[0] == text
    assert narrow[1] == pytest.approx(532 / 66.08, abs=0.01)
    assert wide[1] == 9


def test_line_breaks_do_not_push_a_footer_off_the_page():
    output = editor.add_header_footer(
        make_pdf([(612, 792, 0, False)]), footer_text="one\ntwo\r\nthree\tfour\nfive"
    )
    with fitz.open(stream=output, filetype="pdf") as doc:
        assert [line[0] for line in displayed_lines(doc[0])] == ["one two three four five"]


@pytest.mark.parametrize("field", ["header", "footer"])
def test_text_that_cannot_stay_readable_is_refused(field):
    pdf = make_pdf([(1191, 842, 0, False), (612, 792, 0, False), (420, 595, 0, False)])
    response = TestClient(app).post(
        "/api/edit/header-footer",
        files={"file": ("mixed.pdf", pdf, "application/pdf")},
        data={field: WIDE},
    )
    assert response.status_code == 422
    # The narrowest page decides: (420 - 2 * 40) / (6 * 0.944) = 60.03
    assert response.json()["detail"] == (
        f"The {field} is too long to stay readable on page 3. "
        "Only the first 60 of its 100 characters fit. Shorten it and try again."
    )
    editor.add_header_footer(pdf, header_text=WIDE[:60])
    with pytest.raises(editor.PdfEditError):
        editor.add_header_footer(pdf, header_text=WIDE[:61])


def test_header_footer_api_returns_the_complete_text():
    response = TestClient(app).post(
        "/api/edit/header-footer",
        files={"file": ("wide.pdf", make_pdf(LARGE_PAGES), "application/pdf")},
        data={"header": WIDE},
    )
    assert response.status_code == 200
    with fitz.open(stream=response.content, filetype="pdf") as doc:
        assert all(WIDE in page.get_text() for page in doc)
