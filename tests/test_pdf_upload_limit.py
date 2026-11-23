import pymupdf
import pytest
from fastapi.testclient import TestClient

from app.main import app


def pdf_upload(pages):
    with pymupdf.open() as doc:
        for _ in range(pages):
            doc.new_page()
        return ("sample.pdf", doc.tobytes(), "application/pdf")


@pytest.mark.parametrize(("pages", "status"), [(25, 200), (26, 413)])
def test_pdf_page_boundary(pages, status):
    response = TestClient(app).post("/api/inspect", files={"file": pdf_upload(pages)})
    assert response.status_code == status
    if pages > 25:
        assert "26 pages" in response.json()["detail"]


@pytest.mark.parametrize("route", ["/api/jobs/convert/html", "/api/ai/summarize/file"])
def test_pdf_limit_before_processing(route):
    response = TestClient(app).post(route, files={"file": pdf_upload(26)})
    assert response.status_code == 413


@pytest.mark.parametrize(("second", "status"), [(25, 200), (26, 413)])
def test_merge_checks_each_input(second, status):
    files = [("files", pdf_upload(1)), ("files", pdf_upload(second))]
    response = TestClient(app).post("/api/organize/merge", files=files)
    assert response.status_code == status
