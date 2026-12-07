"""ARQ worker: `run_job` (design Section 15.4), the TTL cleanup cron (Section 5.6), and WorkerSettings.

Start with `arq app.worker.WorkerSettings`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Mapping
from functools import partial
from typing import Any

from arq import cron
from arq.connections import RedisSettings
from redis.asyncio import Redis

from app.cleanup import purge_expired
from app.config import Settings, get_settings
from app.errors import AppError
from app.jobs_store import JobsStore
from app.logging_config import configure_logging
from app.schemas import ErrorCode, JobStatus, TaskType
from app.services import SERVICES
from app.services.base import BasePdfService, JobCancelled, ServiceError
from app.storage import Storage, parse_job_id

log = logging.getLogger("app.worker")

# ARQ ctx keys set by `startup`. ARQ itself owns ctx["redis"] (an ArqRedis without decode_responses).
CTX_SETTINGS = "settings"
CTX_STATE_REDIS = "state_redis"
CTX_JOBS_STORE = "jobs_store"
CTX_STORAGE = "storage"
CTX_SERVICES = "services"  # optional override, used by tests

ARQ_TIMEOUT_MARGIN_SECONDS = 10
HEALTH_CHECK_INTERVAL_SECONDS = 30

UNEXPECTED_MESSAGE = "The task failed unexpectedly."
UNAVAILABLE_MESSAGE = "This task type is not available on the worker."
INTERRUPTED_MESSAGE = "The job was interrupted. Please resubmit."


def _lookup_service(
    services: Mapping[TaskType, type[BasePdfService]], task_type: str
) -> tuple[TaskType | None, type[BasePdfService] | None]:
    try:
        task = TaskType(task_type)
    except ValueError:
        return None, None
    return task, services.get(task)


async def run_job(ctx: dict[str, Any], job_id: str, task_type: str) -> None:
    """Run one job to a terminal state. Never raises, except CancelledError (re-raised for ARQ)."""
    settings: Settings = ctx[CTX_SETTINGS]
    store: JobsStore = ctx[CTX_JOBS_STORE]
    storage: Storage = ctx[CTX_STORAGE]
    services: Mapping[TaskType, type[BasePdfService]] = ctx.get(CTX_SERVICES, SERVICES)

    try:
        jid = parse_job_id(job_id)
    except AppError:
        log.error("rejected a job with an invalid id")
        return

    # 1. queued -> processing. Losing the CAS means the job was cancelled or expired while queued.
    if not await store.try_start(jid):
        log.info("job skipped: no longer queued", extra={"job_id": jid})
        return

    task, service_cls = _lookup_service(services, task_type)
    task_label = task.value if task else "unknown"
    started = time.monotonic()
    status = JobStatus.FAILED
    error_code: ErrorCode | None = None

    try:
        await store.touch_heartbeat(jid)
        if service_cls is None:
            raise ServiceError(ErrorCode.TASK_ERROR, UNAVAILABLE_MESSAGE)
        service = service_cls(
            settings,
            is_cancelled=partial(store.is_cancel_requested, jid),
            heartbeat=partial(store.touch_heartbeat, jid),
        )
        result = await service.run(storage.job_dir(jid))
    except JobCancelled:
        status = JobStatus.CANCELLED
        await store.finish_cancelled(jid)
        try:
            await asyncio.to_thread(storage.trash_and_delete, jid)
        except OSError:
            log.warning("could not delete a cancelled job's files; cleanup will retry", extra={"job_id": jid})
    except ServiceError as exc:
        error_code = exc.code
        if not await store.finish_failed(jid, exc.code, exc.message):
            log.warning("job state changed during processing", extra={"job_id": jid})
    except asyncio.CancelledError:
        # ARQ abort, the ARQ job_timeout backstop, or worker shutdown. The service already killed the
        # process group. Record a terminal state, then let ARQ see the cancellation.
        with contextlib.suppress(Exception):
            if await store.is_cancel_requested(jid):
                status = JobStatus.CANCELLED
                await store.finish_cancelled(jid)
                await asyncio.to_thread(storage.trash_and_delete, jid)
            else:
                error_code = ErrorCode.WORKER_LOST
                await store.finish_failed(jid, ErrorCode.WORKER_LOST, INTERRUPTED_MESSAGE)
        _log_finished(jid, task_label, status, error_code, started)
        raise
    except Exception:
        # Traceback to the server log only. No options, file names, or document content.
        log.exception("task supervision failed", extra={"job_id": jid, "task_type": task_label})
        error_code = ErrorCode.TASK_ERROR
        await store.finish_failed(jid, ErrorCode.TASK_ERROR, UNEXPECTED_MESSAGE)
    else:
        status = JobStatus.COMPLETED
        if not await store.finish_completed(jid, result.output_bytes, result.note):
            status = JobStatus.FAILED
            log.warning("job state changed during processing; result discarded", extra={"job_id": jid})
    finally:
        with contextlib.suppress(Exception):
            await store.clear_runtime_keys(jid)

    _log_finished(jid, task_label, status, error_code, started)


def _log_finished(
    job_id: str, task_label: str, status: JobStatus, error_code: ErrorCode | None, started: float
) -> None:
    log.info(
        "job finished",
        extra={
            "job_id": job_id,
            "task_type": task_label,
            "status": status.value,
            "error_code": error_code.value if error_code else None,
            "duration_ms": int((time.monotonic() - started) * 1000),
        },
    )


async def purge_expired_jobs(ctx: dict[str, Any]) -> None:
    """ARQ cron: every CLEANUP_INTERVAL_MINUTES and once at startup."""
    settings: Settings = ctx[CTX_SETTINGS]
    await purge_expired(ctx[CTX_STORAGE], ctx[CTX_JOBS_STORE], settings.job_ttl_minutes)


async def startup(ctx: dict[str, Any]) -> None:
    configure_logging()
    settings = get_settings()
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    storage = Storage(settings.storage_dir)
    storage.ensure_layout()
    ctx[CTX_SETTINGS] = settings
    ctx[CTX_STATE_REDIS] = redis
    ctx[CTX_JOBS_STORE] = JobsStore(redis, settings.redis_job_ttl_seconds)
    ctx[CTX_STORAGE] = storage


async def shutdown(ctx: dict[str, Any]) -> None:
    redis: Redis | None = ctx.get(CTX_STATE_REDIS)
    if redis is not None:
        await redis.aclose()


def _cron_minutes(interval_minutes: int) -> set[int]:
    return set(range(0, 60, min(interval_minutes, 60)))


_settings = get_settings()


class WorkerSettings:
    functions = [run_job]
    cron_jobs = [
        cron(
            purge_expired_jobs,
            minute=_cron_minutes(_settings.cleanup_interval_minutes),
            run_at_startup=True,
        )
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(_settings.redis_url)
    max_jobs = _settings.worker_max_jobs
    job_timeout = _settings.job_timeout_seconds + ARQ_TIMEOUT_MARGIN_SECONDS  # backstop only
    max_tries = 1  # no automatic retries (design Section 7.4)
    keep_result = 0
    allow_abort_jobs = True
    health_check_interval = HEALTH_CHECK_INTERVAL_SECONDS
