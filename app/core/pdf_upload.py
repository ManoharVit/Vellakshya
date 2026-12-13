"""File size and PDF page limits for incoming uploads."""

import pymupdf
from fastapi import HTTPException, UploadFile

from app.core.config import MAX_UPLOAD_SIZE_BYTES

MAX_PDF_UPLOAD_PAGES = 25


def check_upload_size(size: int | None) -> None:
    if size is not None and size > MAX_UPLOAD_SIZE_BYTES:
        limit_mib = MAX_UPLOAD_SIZE_BYTES // (1024 * 1024)
        raise HTTPException(
            413, f"Payload too large. The file exceeds the {limit_mib} MiB upload limit."
        )


async def read_upload(file: UploadFile) -> bytes:
    check_upload_size(file.size)
    data = await file.read(MAX_UPLOAD_SIZE_BYTES + 1)
    check_upload_size(len(data))
    return data


def read_upload_sync(file: UploadFile) -> bytes:
    check_upload_size(file.size)
    data = file.file.read(MAX_UPLOAD_SIZE_BYTES + 1)
    check_upload_size(len(data))
    return data


def check_pdf_upload(data: bytes) -> None:
    check_upload_size(len(data))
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
