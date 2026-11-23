"""Content-free timing telemetry for deterministic document processing."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

PipelineStage = Literal[
    "extraction",
    "embedding",
    "retrieval",
    "generation",
    "verification",
    "indexing",
    "summarizing",
]

logger = logging.getLogger("vellakshya.pipeline")
logger.setLevel(logging.INFO)
_OPERATION = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SAFE_FIELDS = {
    "batch_size",
    "context_count",
    "document_id",
    "page_count",
    "passage_count",
    "result_count",
    "source_count",
}


@contextmanager
def timed_stage(
    stage: PipelineStage,
    operation: str,
    **safe_fields: str | int | float | bool | None,
) -> Iterator[None]:
    """Emit duration and outcome without logging document or question content."""
    if not _OPERATION.fullmatch(operation):
        raise ValueError("Telemetry operation names must be fixed lowercase identifiers.")
    unknown = set(safe_fields) - _SAFE_FIELDS
    if unknown:
        raise ValueError(f"Unsafe telemetry fields: {', '.join(sorted(unknown))}")

    started = time.perf_counter()
    outcome = "ok"
    try:
        yield
    except BaseException:
        outcome = "error"
        raise
    finally:
        duration_ms = max(0.0, (time.perf_counter() - started) * 1000)
        suffix = " ".join(f"{key}={safe_fields[key]}" for key in sorted(safe_fields))
        logger.info(
            "pipeline_timing stage=%s operation=%s outcome=%s duration_ms=%.3f%s",
            stage,
            operation,
            outcome,
            duration_ms,
            f" {suffix}" if suffix else "",
            extra={
                "pipeline_stage": stage,
                "pipeline_operation": operation,
                "pipeline_outcome": outcome,
                "pipeline_duration_ms": duration_ms,
                "pipeline_fields": dict(safe_fields),
            },
        )
