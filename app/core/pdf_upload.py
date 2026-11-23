"""Page-count policy for incoming PDF files."""

import pymupdf
from fastapi import HTTPException

MAX_PDF_UPLOAD_PAGES = 25


def check_pdf_upload(data: bytes) -> None:
    try:
        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            pages = pdf.page_count
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(422, "Cannot read the PDF page count.") from exc
    if pages > MAX_PDF_UPLOAD_PAGES:
        raise HTTPException(
            413,
            f"This PDF has {pages} pages. Upload a PDF with at most {MAX_PDF_UPLOAD_PAGES} pages.",
        )
