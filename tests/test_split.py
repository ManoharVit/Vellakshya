import io
import zipfile

import fitz
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import organizer

client = TestClient(app)


@pytest.fixture
def pdf():
    with fitz.open() as doc:
        for label in "ABC":
            doc.new_page().insert_text((50, 50), label)
        return doc.tobytes()


def split(pdf, ranges):
    return client.post(
        "/api/organize/split",
        files={"file": ("sample.pdf", pdf, "application/pdf")},
        data={"ranges": ranges},
    )


@pytest.mark.parametrize(
    ("ranges", "position", "group"),
    [
        ("1-2,9", 2, "9"),
        ("3-1", 1, "3-1"),
        ("1,2-3-4", 2, "2-3-4"),
        ("1,foo", 2, "foo"),
        ("1-4", 1, "1-4"),
        ("0-2", 1, "0-2"),
        ("1,,3", 2, ""),
        ("1,", 2, ""),
        ("", 1, ""),
    ],
)
def test_invalid_group_rejects_entire_split(pdf, ranges, position, group):
    response = split(pdf, ranges)
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert f'group {position} ("{group or "empty"}")' in detail
    assert "content-disposition" not in response.headers


def test_late_invalid_group_creates_no_output(pdf, monkeypatch):
    def unexpected_copy(*args, **kwargs):
        pytest.fail("Started copying pages before validating every group")

    monkeypatch.setattr(fitz.Document, "insert_pdf", unexpected_copy)
    with pytest.raises(ValueError, match="group 2"):
        organizer.split_pdf_by_ranges(pdf, "1-2,9")


def page_labels(data):
    with fitz.open(stream=data, filetype="pdf") as doc:
        return [page.get_text().strip() for page in doc]


def test_valid_split_preserves_parts_and_order(pdf):
    response = split(pdf, "1-2, 3")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["split_part_1_pages_1-2.pdf", "split_part_2_pages_3.pdf"]
        assert [page_labels(archive.read(name)) for name in archive.namelist()] == [
            ["A", "B"],
            ["C"],
        ]


def test_single_group_returns_pdf(pdf):
    response = split(pdf, "2 - 3")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert page_labels(response.content) == ["B", "C"]
