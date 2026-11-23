"""Timing telemetry contracts for deterministic PDF analysis."""

from __future__ import annotations

import logging

import pymupdf
import pytest

from app.ai.prepared_pdf import answer_prepared, prepare_pdf, report_prepared
from app.ai.telemetry import timed_stage


def _pdf() -> bytes:
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((72, 100), "The release code is ORBIT-47.")
        page.insert_text((72, 130), "CONFIDENTIAL_TELEMETRY_SENTINEL remains private.")
        return document.tobytes()


def test_pipeline_logs_every_required_stage_without_document_content(caplog) -> None:
    caplog.set_level(logging.INFO, logger="vellakshya.pipeline")

    payload = prepare_pdf(_pdf())
    answer = answer_prepared(payload, "What is the release code?")
    report = report_prepared(payload, "all", "medium")

    assert answer.citations
    assert report.pages_reviewed == 1
    records = [record for record in caplog.records if hasattr(record, "pipeline_stage")]
    stages = {record.pipeline_stage for record in records}
    assert {"extraction", "embedding", "retrieval", "generation", "verification"} <= stages
    assert all(record.pipeline_duration_ms >= 0 for record in records)
    assert all(record.pipeline_outcome == "ok" for record in records)
    messages = "\n".join(record.getMessage() for record in records)
    assert "CONFIDENTIAL_TELEMETRY_SENTINEL" not in messages
    assert "What is the release code" not in messages


def test_failed_stage_logs_error_without_hiding_the_exception(caplog) -> None:
    caplog.set_level(logging.INFO, logger="vellakshya.pipeline")

    with pytest.raises(RuntimeError, match="expected failure"):
        with timed_stage("generation", "test_failure", result_count=0):
            raise RuntimeError("expected failure")

    record = next(record for record in caplog.records if hasattr(record, "pipeline_stage"))
    assert record.pipeline_stage == "generation"
    assert record.pipeline_operation == "test_failure"
    assert record.pipeline_outcome == "error"
    assert record.pipeline_duration_ms >= 0


def test_telemetry_rejects_unapproved_fields() -> None:
    with pytest.raises(ValueError, match="Unsafe telemetry fields"):
        with timed_stage("retrieval", "test_field", question="private query"):
            pass
