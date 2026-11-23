"""Durable upload, indexing, and summary stages for the active PDF."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import time
from typing import Annotated, Literal

import anyio
from anyio import CapacityLimiter, to_process
from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import Float, ForeignKey, LargeBinary, String, Text, delete, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column, undefer

from app.ai.grounded import (
    GroundedAnswer,
    GroundedInputError,
    GroundedReport,
    _report_answer,
    summary_scope,
)
from app.ai.prepared_pdf import ReportDepth, answer_prepared, prepare_pdf, report_prepared
from app.ai.telemetry import timed_stage
from app.core.config import MAX_UPLOAD_SIZE_BYTES
from app.core.pdf_upload import check_pdf_upload
from app.models.db import Base, SessionLocal

router = APIRouter(prefix="/api/ai/workspace-documents", tags=["PDF workspace"])
logger = logging.getLogger(__name__)
_RETENTION = 3600
_STAGE_TIMEOUT = 600
_LEASE = 630
_POLL = 0.5
_SESSION = re.compile(r"[a-f0-9]{64}")
_index_slot = CapacityLimiter(1)


def _bounded_summary_concurrency(value: str | None) -> int:
    try:
        requested = int(value or "3")
    except ValueError:
        requested = 3
    return min(4, max(2, requested))


SUMMARY_CONCURRENCY = _bounded_summary_concurrency(
    os.getenv("DOCUMENT_SUMMARY_CONCURRENCY")
)
_summary_slot = CapacityLimiter(SUMMARY_CONCURRENCY)
_queries = CapacityLimiter(2)
WorkspaceSession = Annotated[str, Header(alias="X-Workspace-Session")]
WorkerStage = Literal["indexing", "summarizing"]


class WorkspaceDocument(Base):
    __tablename__ = "workspace_ai_documents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_hash: Mapped[str] = mapped_column(String(64), index=True)
    stage: Mapped[str] = mapped_column(String(24), index=True)
    expires_at: Mapped[float] = mapped_column(Float, index=True)
    lease_until: Mapped[float] = mapped_column(Float)
    lease: Mapped[str | None] = mapped_column(String(64))
    retrieval_mode: Mapped[str] = mapped_column(String(100), default="pending")
    pdf_data: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    evidence: Mapped[str | None] = mapped_column(Text, deferred=True)
    summary: Mapped[str | None] = mapped_column(Text, deferred=True)


class WorkspaceAnswer(Base):
    __tablename__ = "workspace_ai_answers"
    document_id: Mapped[str] = mapped_column(
        ForeignKey("workspace_ai_documents.id", ondelete="CASCADE"), primary_key=True
    )
    question_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    answer: Mapped[str] = mapped_column(Text)


def _cached_answer(doc_id: str, question: str) -> GroundedAnswer | None:
    key = hashlib.sha256(question.encode()).hexdigest()
    with SessionLocal() as db:
        row = db.get(WorkspaceAnswer, (doc_id, key))
        return GroundedAnswer.model_validate_json(row.answer) if row else None


def _save_answer(doc_id: str, owner: str, question: str, answer: GroundedAnswer) -> None:
    key = hashlib.sha256(question.encode()).hexdigest()
    with SessionLocal() as db:
        exists = db.scalar(
            select(WorkspaceDocument.id).where(
                WorkspaceDocument.id == doc_id,
                WorkspaceDocument.session_hash == owner,
                WorkspaceDocument.expires_at > time.time(),
            )
        )
        if exists is not None:
            db.merge(
                WorkspaceAnswer(
                    document_id=doc_id, question_hash=key, answer=answer.model_dump_json()
                )
            )
            try:
                db.commit()
            except IntegrityError:
                db.rollback()  # A concurrent deletion wins over answer caching.


class DocumentStatus(BaseModel):
    id: str
    stage: str
    chat_ready: bool
    summary_ready: bool
    expires_at: float
    retrieval_mode: str = "pending"


class Question(BaseModel):
    question: str = Field(min_length=1, max_length=300)


def _owner(session: str) -> str:
    if not _SESSION.fullmatch(session):
        raise HTTPException(401, "A valid document session is required.")
    return hashlib.sha256(session.encode()).hexdigest()


def _status(document: WorkspaceDocument) -> DocumentStatus:
    return DocumentStatus(
        id=document.id,
        stage=document.stage,
        chat_ready=document.stage in {"indexed", "summarizing", "ready", "summary_failed"},
        summary_ready=document.stage == "ready",
        expires_at=document.expires_at,
        retrieval_mode=document.retrieval_mode or "pending",
    )


def _lookup(doc_id: str, owner: str, *columns: str) -> WorkspaceDocument:
    now = time.time()
    query = select(WorkspaceDocument).where(
        WorkspaceDocument.id == doc_id,
        WorkspaceDocument.session_hash == owner,
        WorkspaceDocument.expires_at > now,
    )
    for column in columns:
        query = query.options(undefer(getattr(WorkspaceDocument, column)))
    with SessionLocal() as db:
        doc = db.scalar(query)
    if doc is None:
        raise HTTPException(404, "This PDF session is unavailable.")
    return doc


@router.post("", status_code=202, response_model=DocumentStatus)
def upload_pdf(file: Annotated[UploadFile, File()], session: WorkspaceSession) -> DocumentStatus:
    owner = _owner(session)
    if file.size is not None and file.size > MAX_UPLOAD_SIZE_BYTES:
        raise HTTPException(413, "The PDF exceeds the 30 MiB upload limit.")
    data = file.file.read(MAX_UPLOAD_SIZE_BYTES + 1)
    if len(data) > MAX_UPLOAD_SIZE_BYTES:
        raise HTTPException(413, "The PDF exceeds the 30 MiB upload limit.")
    if b"%PDF-" not in data[:1024]:
        raise HTTPException(422, "Upload a readable PDF.")
    check_pdf_upload(data)
    configuration = json.dumps(
        {
            "document_ai_provider": "none",
            "retrieval_min_cosine": os.getenv("DOCUMENT_RETRIEVAL_MIN_COSINE", "0.60"),
            "ocr_languages": os.getenv("DOCUMENT_OCR_LANGUAGES", "eng"),
            "summary_tessdata": os.getenv("VELLAKSHYA_SUMMARY_TESSDATA", ""),
        },
        sort_keys=True,
    ).encode()
    document_id = hashlib.sha256(
        b"document-pipeline-v9" + configuration + owner.encode() + hashlib.sha256(data).digest()
    ).hexdigest()
    now = time.time()
    with SessionLocal() as db:
        existing = db.get(WorkspaceDocument, document_id)
        if existing is not None and existing.expires_at > now:
            return _status(existing)
        db.execute(
            delete(WorkspaceDocument).where(
                WorkspaceDocument.id == document_id, WorkspaceDocument.expires_at <= now
            )
        )
        document = WorkspaceDocument(
            id=document_id,
            session_hash=owner,
            stage="queued",
            expires_at=now + _RETENTION,
            lease_until=0,
            pdf_data=data,
        )
        accepted = _status(document)
        db.add(document)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return _status(_lookup(document_id, owner))
        return accepted


@router.get("/{doc_id}", response_model=DocumentStatus)
def document_status(doc_id: str, session: WorkspaceSession) -> DocumentStatus:
    return _status(_lookup(doc_id, _owner(session)))


@router.post("/{doc_id}/retry", response_model=DocumentStatus)
def retry_document(doc_id: str, session: WorkspaceSession) -> DocumentStatus:
    owner = _owner(session)
    with SessionLocal() as db:
        for current, next_stage in (("processing_failed", "queued"), ("summary_failed", "indexed")):
            db.execute(
                update(WorkspaceDocument)
                .where(
                    WorkspaceDocument.id == doc_id,
                    WorkspaceDocument.session_hash == owner,
                    WorkspaceDocument.stage == current,
                    WorkspaceDocument.expires_at > time.time(),
                )
                .values(stage=next_stage, lease=None, lease_until=0)
            )
        db.commit()
    return _status(_lookup(doc_id, owner))


@router.delete("/{doc_id}", status_code=204)
def delete_document(doc_id: str, session: WorkspaceSession) -> None:
    owner = _owner(session)
    with SessionLocal() as db:
        db.execute(
            delete(WorkspaceDocument).where(
                WorkspaceDocument.id == doc_id, WorkspaceDocument.session_hash == owner
            )
        )
        db.commit()


def _check_failure(doc: WorkspaceDocument) -> None:
    if doc.stage == "invalid_pdf":
        raise HTTPException(422, "Upload a readable, unlocked PDF.")
    if doc.stage == "processing_failed":
        raise HTTPException(503, "Index preparation failed. Retry the document.")


def _read_summary(doc: WorkspaceDocument) -> GroundedReport:
    if doc.summary is not None:
        return GroundedReport.model_validate_json(doc.summary)
    _check_failure(doc)
    if doc.stage == "summary_failed":
        raise HTTPException(503, "Summary preparation failed. Retry the document.")
    raise HTTPException(409, "The summary is still being prepared.")


@router.post("/{doc_id}/ask", response_model=GroundedAnswer)
async def ask_document(doc_id: str, session: WorkspaceSession, request: Question) -> GroundedAnswer:
    owner = _owner(session)
    question = " ".join(request.question.strip().rstrip("?.").split())
    scope = summary_scope(question)
    if scope == "all":
        doc = await anyio.to_thread.run_sync(_lookup, doc_id, owner, "summary")
        return _report_answer(_read_summary(doc))
    doc = await anyio.to_thread.run_sync(_lookup, doc_id, owner, "evidence")
    _check_failure(doc)
    if doc.evidence is None:
        raise HTTPException(409, "The PDF is still being indexed.")
    if scope is None:
        cached = await anyio.to_thread.run_sync(_cached_answer, doc_id, question)
        if cached is not None:
            return cached
    try:
        if scope is not None:
            report = await to_process.run_sync(
                report_prepared,
                doc.evidence,
                scope,
                "medium",
                cancellable=True,
                limiter=_queries,
            )
            result = _report_answer(report)
        else:
            result = await to_process.run_sync(
                answer_prepared, doc.evidence, question, limiter=_queries
            )
    except GroundedInputError as error:
        raise HTTPException(422, str(error)) from error
    except (ValueError, KeyError, TypeError) as error:
        raise HTTPException(503, "PDF analysis failed. Try again shortly.") from error
    await anyio.to_thread.run_sync(_lookup, doc_id, owner)
    if scope is None:
        await anyio.to_thread.run_sync(_save_answer, doc_id, owner, question, result)
    return result


@router.post("/{doc_id}/report", response_model=GroundedReport)
async def get_report(
    doc_id: str,
    session: WorkspaceSession,
    page_range: Annotated[str, Form(max_length=256)] = "all",
    depth: Annotated[ReportDepth, Form()] = "medium",
) -> GroundedReport:
    owner = _owner(session)
    default = page_range.strip().lower() in {"", "all", "*"} and depth == "medium"
    doc = await anyio.to_thread.run_sync(
        _lookup, doc_id, owner, "summary" if default else "evidence"
    )
    if default:
        return _read_summary(doc)
    _check_failure(doc)
    if doc.evidence is None:
        raise HTTPException(409, "The PDF is still being indexed.")
    try:
        result = await to_process.run_sync(
            report_prepared, doc.evidence, page_range, depth, cancellable=True, limiter=_queries
        )
    except GroundedInputError as error:
        raise HTTPException(422, str(error)) from error
    await anyio.to_thread.run_sync(_lookup, doc_id, owner)
    return result


def _claim(stage: WorkerStage) -> tuple[str, WorkerStage, str, bytes | str | None] | None:
    now = time.time()
    queued = "queued" if stage == "indexing" else "indexed"
    with SessionLocal() as db:
        rows = db.execute(
            select(WorkspaceDocument.id, WorkspaceDocument.stage, WorkspaceDocument.lease_until)
            .where(
                WorkspaceDocument.expires_at > now,
                or_(
                    WorkspaceDocument.stage == queued,
                    (WorkspaceDocument.stage == stage) & (WorkspaceDocument.lease_until < now),
                ),
            )
            .order_by(WorkspaceDocument.expires_at)
            .limit(8)
        ).all()
        for document_id, old, previous_lease in rows:
            lease = secrets.token_hex(16)
            claim = db.execute(
                update(WorkspaceDocument)
                .where(
                    WorkspaceDocument.id == document_id,
                    WorkspaceDocument.stage == old,
                    WorkspaceDocument.lease_until == previous_lease,
                    WorkspaceDocument.expires_at > now,
                )
                .values(stage=stage, lease=lease, lease_until=now + _LEASE)
            )
            if isinstance(claim, CursorResult) and claim.rowcount == 1:
                db.commit()
                field = (
                    WorkspaceDocument.pdf_data
                    if stage == "indexing"
                    else WorkspaceDocument.evidence
                )
                payload = db.scalar(
                    select(field).where(
                        WorkspaceDocument.id == document_id,
                        WorkspaceDocument.lease == lease,
                    )
                )
                return document_id, stage, lease, payload
        db.commit()
    return None


def _finish(document_id: str, lease: str, stage: str, **values: str | None) -> None:
    with SessionLocal() as db:
        db.execute(
            update(WorkspaceDocument)
            .where(
                WorkspaceDocument.id == document_id,
                WorkspaceDocument.lease == lease,
                WorkspaceDocument.expires_at > time.time(),
            )
            .values(stage=stage, lease=None, lease_until=0, **values)
        )
        db.commit()


def _write_summary(evidence: str) -> str:
    return report_prepared(evidence, "all", "medium").model_dump_json()


def _purge() -> None:
    with SessionLocal() as db:
        db.execute(delete(WorkspaceDocument).where(WorkspaceDocument.expires_at <= time.time()))
        db.commit()


async def _run_claim(
    doc_id: str, stage: WorkerStage, lease: str, payload: bytes | str | None
) -> None:
    values: dict[str, str | None] = {}
    try:
        with timed_stage(stage, "workspace_job", document_id=doc_id[:12]):
            with anyio.fail_after(_STAGE_TIMEOUT):
                if stage == "indexing" and isinstance(payload, bytes):
                    result = await to_process.run_sync(
                        prepare_pdf, payload, cancellable=True, limiter=_index_slot
                    )
                    next_stage, values = (
                        "indexed",
                        {
                            "evidence": result,
                            "pdf_data": None,
                            "retrieval_mode": json.loads(result)["embedding_model"],
                        },
                    )
                elif stage == "summarizing" and isinstance(payload, str):
                    result = await to_process.run_sync(
                        _write_summary, payload, cancellable=True, limiter=_summary_slot
                    )
                    next_stage, values = "ready", {"summary": result}
                else:
                    return
    except GroundedInputError:
        next_stage, values = "invalid_pdf", {"pdf_data": None}
    except Exception as error:
        logger.warning("PDF workspace stage %s failed (%s).", stage, type(error).__name__)
        next_stage = "processing_failed" if stage == "indexing" else "summary_failed"
    await anyio.to_thread.run_sync(lambda: _finish(doc_id, lease, next_stage, **values))


async def run_workspace_worker(stage: WorkerStage) -> None:
    next_cleanup = 0.0
    while True:
        try:
            if stage == "indexing" and time.monotonic() >= next_cleanup:
                await anyio.to_thread.run_sync(_purge)
                next_cleanup = time.monotonic() + 60
            job = await anyio.to_thread.run_sync(_claim, stage)
            if job is None:
                await anyio.sleep(_POLL)
            else:
                await _run_claim(*job)
        except Exception:
            logger.exception("Could not process a PDF workspace job.")
            await anyio.sleep(2)


def start_workspace_workers(tasks: anyio.abc.TaskGroup) -> None:
    """Start one indexer and a bounded batch of concurrent summary workers."""
    tasks.start_soon(run_workspace_worker, "indexing")
    for _ in range(SUMMARY_CONCURRENCY):
        tasks.start_soon(run_workspace_worker, "summarizing")
