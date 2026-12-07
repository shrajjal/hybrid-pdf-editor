"""Thin wrapper around ARQ, so routes depend on a small interface that tests can replace."""

from __future__ import annotations

import contextlib
import logging
from typing import Protocol

from arq.connections import ArqRedis
from arq.constants import default_queue_name
from arq.jobs import Job

log = logging.getLogger("app.queue")

RUN_JOB_FUNCTION = "run_job"


class EnqueueError(Exception):
    pass


class JobQueue(Protocol):
    async def enqueue(self, job_id: str, task_type: str) -> None: ...
    async def abort(self, job_id: str) -> None: ...
    async def depth(self) -> int: ...


class ArqQueue:
    def __init__(self, pool: ArqRedis, queue_name: str = default_queue_name) -> None:
        self.pool = pool
        self.queue_name = queue_name

    async def enqueue(self, job_id: str, task_type: str) -> None:
        try:
            job = await self.pool.enqueue_job(
                RUN_JOB_FUNCTION, job_id, task_type, _job_id=job_id, _queue_name=self.queue_name
            )
        except Exception as exc:
            raise EnqueueError("enqueue failed") from exc
        if job is None:  # ARQ returns None when a job with this ID already exists
            raise EnqueueError("duplicate job id")

    async def abort(self, job_id: str) -> None:
        """Best effort. The worker's compare-and-set skips cancelled jobs even if this fails."""
        with contextlib.suppress(Exception):
            await Job(job_id, self.pool, _queue_name=self.queue_name).abort(timeout=0)

    async def depth(self) -> int:
        return int(await self.pool.zcard(self.queue_name))
