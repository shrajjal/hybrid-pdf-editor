"""Shared helpers for the M3 tests: a probe service that runs `tests.child_tasks`, and job setup."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from app.jobs_store import JobsStore, iso, utcnow
from app.schemas import StrictModel, TaskType
from app.services.base import BasePdfService
from app.storage import INPUT_PDF, Storage
from tests.pdfs import make_pdf

BACKEND_ROOT = Path(__file__).resolve().parents[1]


class ProbeOptions(StrictModel):
    mode: str
    seconds: float = 0
    note: str | None = None


class ProbeService(BasePdfService):
    """Runs the test-only child with short timings so kill paths finish quickly."""

    task_type: ClassVar[TaskType] = TaskType.COMPRESS
    options_model: ClassVar[type[StrictModel]] = ProbeOptions
    entrypoint: ClassVar[str] = "tests.child_tasks"
    kill_grace_seconds: ClassVar[float] = 0.5
    cancel_poll_seconds: ClassVar[float] = 0.05
    heartbeat_interval_seconds: ClassVar[float] = 0.2


async def make_job(
    storage: Storage,
    store: JobsStore,
    options: dict[str, Any] | None = None,
    *,
    task: TaskType = TaskType.COMPRESS,
    created_at: datetime | None = None,
) -> str:
    """Create a queued job the way the gateway does: directory, input, options, meta, Redis state."""
    job_id = str(uuid.uuid4())
    storage.create_job_dir(job_id)
    data = make_pdf()
    (storage.job_dir(job_id) / INPUT_PDF).write_bytes(data)
    storage.write_options(job_id, options if options is not None else {"mode": "copy"})
    created = created_at or utcnow()
    storage.write_meta(
        job_id, {"created_at": iso(created), "task_type": task.value, "input_bytes": len(data)}
    )
    await store.create_queued(job_id, task, len(data), created)
    return job_id


def make_job_dir(tmp_path: Path, options: dict[str, Any]) -> Path:
    """A bare job directory for service-level tests (no Redis)."""
    job_dir = tmp_path / str(uuid.uuid4())
    job_dir.mkdir()
    (job_dir / INPUT_PDF).write_bytes(make_pdf())
    (job_dir / "options.json").write_text(json.dumps(options))
    return job_dir


async def wait_for_file(path: Path, max_wait_seconds: float = 15.0) -> bool:
    deadline = time.monotonic() + max_wait_seconds
    while time.monotonic() < deadline:
        if await asyncio.to_thread(lambda: path.exists() and path.stat().st_size > 0):
            return True
        await asyncio.sleep(0.02)
    return False
