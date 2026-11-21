"""
Vellakshya Asynchronous Job Queue System.
Backed by Valkey 9.x (BSD-3-Clause) / Redis with seamless local fallback to Fakeredis.
Orchestrates worker jobs and offloads untrusted PDF processing to the sandbox.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import fakeredis
import redis

from app.services.sandbox import (
    SandboxExecutionError,
    SandboxMemoryLimitError,
    SandboxTimeoutError,
    run_sandboxed_task,
)

logger = logging.getLogger("vellakshya.queue")

ARTIFACTS_DIR = Path(
    os.environ.get(
        "JOB_ARTIFACTS_DIR", str(Path(__file__).resolve().parents[2] / "data" / "job_artifacts")
    )
)
ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_JOB_TTL_SECONDS = 86400  # 24 hours retention TTL (F12)


def cleanup_expired_artifacts(max_age_seconds: int = DEFAULT_JOB_TTL_SECONDS) -> int:
    """Purges worker job artifact directories older than max_age_seconds (F12)."""
    now = time.time()
    purged = 0
    if not ARTIFACTS_DIR.exists():
        return 0
    for item in ARTIFACTS_DIR.iterdir():
        if item.is_dir():
            try:
                mtime = item.stat().st_mtime
                if (now - mtime) > max_age_seconds:
                    import shutil

                    shutil.rmtree(item, ignore_errors=True)
                    purged += 1
            except Exception:
                pass
    return purged


def _sanitize_url(url: str) -> str:
    """Masks credentials from connection URLs to prevent secret leakage in logs."""
    try:
        parts = urlsplit(url)
        if parts.password or parts.username:
            netloc = parts.netloc.split("@")[-1]
            return urlunsplit(
                (parts.scheme, f"***@{netloc}", parts.path, parts.query, parts.fragment)
            )
    except Exception:
        pass
    return url


@dataclass
class JobInfo:
    id: str
    task: str
    status: str  # "queued", "processing", "succeeded", "failed", "cancelled"
    progress: int = 0  # 0 to 100
    stage: str = "queued"
    filename: str = "document.pdf"
    output_filename: str = ""
    media_type: str = "application/octet-stream"
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    duration_ms: Optional[float] = None
    metrics: dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    owner_id: str = "anonymous"
    parameters: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class JobQueue:
    """
    Asynchronous job dispatcher and worker pool.
    Supports Valkey 9.x (BSD) and Redis protocols transparently.
    """

    def __init__(self, redis_url: Optional[str] = None):
        self.redis_url = (
            redis_url
            or os.environ.get("VALKEY_URL")
            or os.environ.get("REDIS_URL", "redis://localhost:6379/0")
        )
        self.client: redis.Redis = self._init_redis_client()
        self._worker_task: Optional[asyncio.Task] = None
        self._is_running: bool = False
        self._last_recovery = 0.0

    def _init_redis_client(self) -> redis.Redis:
        """
        Attempts live Valkey/Redis connection; falls back to Fakeredis seamlessly.
        """
        try:
            r = redis.from_url(self.redis_url, socket_connect_timeout=1.0)
            r.ping()
            logger.info(
                "Connected to live Valkey/Redis server at %s", _sanitize_url(self.redis_url)
            )
            return r
        except Exception as err:
            logger.info(
                "Valkey/Redis server unavailable (%s); using in-memory Fakeredis backend", err
            )
            return fakeredis.FakeRedis()

    def start_worker(self):
        """Starts the background worker queue processor."""
        if not self._is_running:
            loop = asyncio.get_running_loop()
            self._worker_task = loop.create_task(self._process_queue_loop())
            self._is_running = True
            logger.info("Vellakshya Job Queue worker started.")

    async def stop_worker(self):
        """Stops the background worker loop gracefully."""
        self._is_running = False
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            logger.info("Vellakshya Job Queue worker stopped.")

    def _job_key(self, job_id: str) -> str:
        return f"job:{job_id}"

    def _save_job_state(self, job: JobInfo):
        previous = self.get_job(job.id)
        if previous and previous.status == "cancelled" and job.status != "cancelled":
            return
        key = self._job_key(job.id)
        raw_data = json.dumps(job.to_dict())
        self.client.set(key, raw_data, ex=DEFAULT_JOB_TTL_SECONDS)

    def get_job(self, job_id: str) -> Optional[JobInfo]:
        key = self._job_key(job_id)
        raw_data = self.client.get(key)
        if not raw_data:
            return None
        data = json.loads(raw_data.decode("utf-8") if isinstance(raw_data, bytes) else raw_data)
        return JobInfo(**data)

    def list_jobs(self, limit: int = 50, owner_id: Optional[str] = None) -> list[JobInfo]:
        job_ids = self.client.lrange("jobs:history", 0, limit * 2)
        results: list[JobInfo] = []
        for jid in job_ids:
            jid_str = jid.decode("utf-8") if isinstance(jid, bytes) else str(jid)
            job = self.get_job(jid_str)
            if job:
                if owner_id is not None and job.owner_id != owner_id:
                    continue
                results.append(job)
                if len(results) >= limit:
                    break
        return results

    async def enqueue(
        self,
        task: str,
        pdf_bytes: bytes,
        filename: str = "document.pdf",
        params: Optional[dict[str, Any]] = None,
        owner_id: str = "anonymous",
    ) -> JobInfo:
        if params is None:
            params = {}

        job_id = str(uuid.uuid4())
        base_name = Path(filename).name.replace("\\", "_").replace("/", "_")
        base_name = Path(base_name).stem or "document"

        # Determine target output filename
        if task in ("html_fixed", "html_semantic"):
            out_filename = f"{base_name}.html"
            media_type = "text/html"
        elif task == "images_zip":
            out_filename = f"{base_name}_images.zip"
            media_type = "application/zip"
        elif task == "markdown":
            out_filename = f"{base_name}.md"
            media_type = "text/markdown"
        else:
            out_filename = f"{base_name}_output.bin"
            media_type = "application/octet-stream"

        job = JobInfo(
            id=job_id,
            task=task,
            status="queued",
            progress=0,
            stage="queued",
            filename=filename,
            output_filename=out_filename,
            media_type=media_type,
            created_at=time.time(),
            owner_id=owner_id,
            parameters=params,
        )

        # Inputs must be available to a separate process/container sharing this volume.
        input_dir = ARTIFACTS_DIR / job_id
        input_dir.mkdir(parents=True, exist_ok=True)
        input_file = input_dir / "input.pdf"
        input_file.write_bytes(pdf_bytes)

        # Store initial job state in Redis
        self._save_job_state(job)
        self.client.lpush("jobs:history", job_id)

        # Enqueue job ID with parameters
        queue_payload = json.dumps({"job_id": job_id, "params": params})
        self.client.lpush("jobs:queue", queue_payload)

        safe_log_name = Path(filename).name[:24]
        logger.info("Enqueued job %s (%s) for file %s", job_id, task, safe_log_name)
        return job

    async def _process_queue_loop(self):
        while self._is_running:
            try:
                if time.monotonic() - self._last_recovery > 45:
                    self._last_recovery = time.monotonic()
                    self._recover_jobs()
                # Non-blocking pop from queue
                raw_item = self.client.rpop("jobs:queue")
                if not raw_item:
                    await asyncio.sleep(0.15)
                    continue

                item = json.loads(
                    raw_item.decode("utf-8") if isinstance(raw_item, bytes) else raw_item
                )
                job_id = item["job_id"]
                params = item.get("params", {})

                job = self.get_job(job_id)
                if not job or job.status not in {"queued", "processing"}:
                    continue

                # Execute job in sandbox
                await self._execute_job(job, params)

            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.error("Queue loop error: %s", err, exc_info=True)
                await asyncio.sleep(0.5)

    def _recover_jobs(self):
        for job in self.list_jobs(limit=1000):
            if job.status in {"queued", "processing"} and not self.client.exists(
                f"job:lease:{job.id}"
            ):
                self.client.lpush(
                    "jobs:queue", json.dumps({"job_id": job.id, "params": job.parameters})
                )

    async def _execute_job(self, job: JobInfo, params: dict[str, Any]):
        lock = f"job:lease:{job.id}"
        lease = str(uuid.uuid4())
        if not self.client.set(lock, lease, nx=True, ex=40):
            return
        job.status = "processing"
        job.stage = "sandbox_initializing"
        job.progress = 15
        job.started_at = time.time()
        self._save_job_state(job)

        input_file = ARTIFACTS_DIR / job.id / "input.pdf"
        pdf_bytes = input_file.read_bytes() if input_file.is_file() else None
        if not pdf_bytes:
            job.status = "failed"
            job.stage = "failed"
            job.error = "Input payload expired or unavailable."
            job.completed_at = time.time()
            self._save_job_state(job)
            self.client.delete(lock)
            return

        try:
            job.stage = "sandbox_executing"
            job.progress = 40
            self._save_job_state(job)

            # Delegate to isolated sandbox subprocess
            output_bytes, media_type, metrics = await run_sandboxed_task(
                task=job.task,
                pdf_bytes=pdf_bytes,
                params=params,
                timeout_seconds=30,
                max_memory_mb=512,
            )

            job.stage = "persisting_artifact"
            job.progress = 85
            self._save_job_state(job)

            # A cancellation must not be overwritten by a late worker result.
            current = self.get_job(job.id)
            if current and current.status == "cancelled":
                return

            # Persist output artifact
            artifact_dir = ARTIFACTS_DIR / job.id
            artifact_dir.mkdir(parents=True, exist_ok=True)
            artifact_path = artifact_dir / job.output_filename
            artifact_path.write_bytes(output_bytes)

            # Finalize succeeded state
            job.status = "succeeded"
            job.stage = "completed"
            job.progress = 100
            job.completed_at = time.time()
            job.duration_ms = metrics.get("duration_ms", 0.0)
            job.metrics = metrics
            job.media_type = media_type
            self._save_job_state(job)
            logger.info("Job %s succeeded in %.2f ms", job.id, job.duration_ms)

        except asyncio.CancelledError:
            current = self.get_job(job.id)
            if current and current.status != "cancelled":
                job.status, job.stage = "queued", "queued"
                self._save_job_state(job)
                self.client.lpush("jobs:queue", json.dumps({"job_id": job.id, "params": params}))
            raise
        except SandboxTimeoutError as err:
            job.status = "failed"
            job.stage = "timeout"
            job.error = str(err)
            job.completed_at = time.time()
            self._save_job_state(job)
            logger.warning("Job %s timed out: %s", job.id, err)

        except SandboxMemoryLimitError as err:
            job.status = "failed"
            job.stage = "out_of_memory"
            job.error = str(err)
            job.completed_at = time.time()
            self._save_job_state(job)
            logger.warning("Job %s hit memory limit: %s", job.id, err)

        except SandboxExecutionError as err:
            job.status = "failed"
            job.stage = "execution_error"
            job.error = str(err)
            job.completed_at = time.time()
            self._save_job_state(job)
            logger.warning("Job %s failed: %s", job.id, err)

        except Exception as err:
            job.status = "failed"
            job.stage = "system_error"
            job.error = f"Unhandled error: {err}"
            job.completed_at = time.time()
            self._save_job_state(job)
            logger.error("Job %s unhandled error: %s", job.id, err, exc_info=True)

        finally:
            current = self.get_job(job.id)
            if current and current.status in {"succeeded", "failed", "cancelled"}:
                input_file.unlink(missing_ok=True)
            if self.client.get(lock) == lease.encode():
                self.client.delete(lock)

    def get_job_artifact(self, job_id: str) -> Optional[tuple[bytes, str, str]]:
        job = self.get_job(job_id)
        if not job or job.status != "succeeded":
            return None

        artifact_path = ARTIFACTS_DIR / job.id / job.output_filename
        if not artifact_path.exists():
            return None

        return artifact_path.read_bytes(), job.media_type, job.output_filename

    def cancel_job(self, job_id: str) -> bool:
        job = self.get_job(job_id)
        if not job:
            return False
        if job.status in ("succeeded", "failed", "cancelled"):
            return False

        job.status = "cancelled"
        job.stage = "cancelled"
        job.completed_at = time.time()
        self._save_job_state(job)
        (ARTIFACTS_DIR / job_id / "input.pdf").unlink(missing_ok=True)
        return True


# Global Singleton Job Queue
queue_instance = JobQueue()
