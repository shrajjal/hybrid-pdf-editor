"""run_job state transitions (design Section 15.4) against fakeredis, plus WorkerSettings wiring.

Most tests use in-process fake services. One end-to-end test runs the real supervisor with the
test-only child entrypoint (`tests.child_tasks`).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, ClassVar

import pytest
from redis.asyncio import Redis

from app import worker
from app.config import Settings
from app.jobs_store import JobsStore, cancel_key, heartbeat_key
from app.queue import RUN_JOB_FUNCTION
from app.schemas import ErrorCode, StrictModel, TaskType
from app.services.base import BasePdfService, JobCancelled, ServiceError, ServiceResult
from app.storage import INPUT_PDF, Storage
from tests.pdfs import make_pdf
from tests.probe import BACKEND_ROOT, ProbeOptions, ProbeService, make_job


@pytest.fixture
def storage(settings: Settings) -> Storage:
    s = Storage(settings.storage_dir)
    s.ensure_layout()
    return s


@pytest.fixture
def store(redis: Redis, settings: Settings) -> JobsStore:
    return JobsStore(redis, settings.redis_job_ttl_seconds)


@pytest.fixture
def ctx(settings: Settings, store: JobsStore, storage: Storage) -> dict[str, Any]:
    return {
        worker.CTX_SETTINGS: settings,
        worker.CTX_JOBS_STORE: store,
        worker.CTX_STORAGE: storage,
        worker.CTX_SERVICES: {},
    }


class FakeService(BasePdfService):
    """Skips the subprocess: `behaviour` decides what run() does."""

    task_type: ClassVar[TaskType] = TaskType.COMPRESS
    options_model: ClassVar[type[StrictModel]] = ProbeOptions
    entrypoint: ClassVar[str] = "unused"
    behaviour: ClassVar[str] = "complete"
    instances: ClassVar[int] = 0
    hook: ClassVar[Any] = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        type(self).instances += 1

    async def run(self, job_dir: Path) -> ServiceResult:
        if self.hook is not None:
            await self.hook(job_dir)
        if self.behaviour == "complete":
            out = job_dir / "output.pdf"
            out.write_bytes(make_pdf())
            return ServiceResult(out, out.stat().st_size, "no_gain")
        if self.behaviour == "fail":
            raise ServiceError(ErrorCode.PDF_CORRUPT, "The PDF could not be opened.")
        if self.behaviour == "cancel":
            raise JobCancelled
        if self.behaviour == "boom":
            raise RuntimeError("secret document text")
        if self.behaviour == "hang":
            await asyncio.sleep(3600)
        raise AssertionError("unknown behaviour")


def fake(behaviour: str, hook: Any = None) -> type[FakeService]:
    # staticmethod stops Python from binding the hook as a method (which would pass `self` too).
    attrs: dict[str, Any] = {
        "behaviour": behaviour,
        "instances": 0,
        "hook": staticmethod(hook) if hook is not None else None,
    }
    return type(f"Fake_{behaviour}", (FakeService,), attrs)


async def job_state(store: JobsStore, job_id: str) -> dict[str, str]:
    job = await store.get(job_id)
    assert job is not None
    return job


# ---------------------------------------------------------------- terminal states


async def test_completed(ctx: dict[str, Any], store: JobsStore, storage: Storage, redis: Redis) -> None:
    ctx[worker.CTX_SERVICES] = {TaskType.COMPRESS: fake("complete")}
    job_id = await make_job(storage, store)
    await redis.set(cancel_key(job_id), "stale")
    await worker.run_job(ctx, job_id, "compress")
    job = await job_state(store, job_id)
    assert job["status"] == "completed"
    # make_pdf() embeds a random /ID, so compare with the file actually written, not a fresh build.
    assert int(job["output_bytes"]) == storage.output_path(job_id).stat().st_size
    assert job["note"] == "no_gain"
    assert job["started_at"] and job["finished_at"]
    assert not await redis.exists(heartbeat_key(job_id), cancel_key(job_id))
    assert 0 < await store.ttl_of(job_id) <= ctx[worker.CTX_SETTINGS].redis_job_ttl_seconds


async def test_service_error_marks_failed(ctx: dict[str, Any], store: JobsStore, storage: Storage) -> None:
    ctx[worker.CTX_SERVICES] = {TaskType.COMPRESS: fake("fail")}
    job_id = await make_job(storage, store)
    await worker.run_job(ctx, job_id, "compress")
    job = await job_state(store, job_id)
    assert job["status"] == "failed"
    assert job["error_code"] == "PDF_CORRUPT"
    assert job["error_message"] == "The PDF could not be opened."
    assert storage.job_dir_exists(job_id)  # kept until TTL so the status stays explainable


async def test_cancelled_deletes_directory(ctx: dict[str, Any], store: JobsStore, storage: Storage) -> None:
    ctx[worker.CTX_SERVICES] = {TaskType.COMPRESS: fake("cancel")}
    job_id = await make_job(storage, store)
    await worker.run_job(ctx, job_id, "compress")
    assert (await job_state(store, job_id))["status"] == "cancelled"
    assert not storage.job_dir_exists(job_id)


async def test_unexpected_exception_is_generic_task_error(
    ctx: dict[str, Any], store: JobsStore, storage: Storage
) -> None:
    ctx[worker.CTX_SERVICES] = {TaskType.COMPRESS: fake("boom")}
    job_id = await make_job(storage, store)
    await worker.run_job(ctx, job_id, "compress")
    job = await job_state(store, job_id)
    assert job["status"] == "failed" and job["error_code"] == "TASK_ERROR"
    assert "secret" not in job["error_message"]


async def test_unregistered_task_type_fails(ctx: dict[str, Any], store: JobsStore, storage: Storage) -> None:
    job_id = await make_job(storage, store, task=TaskType.OCR)
    await worker.run_job(ctx, job_id, "ocr")  # CTX_SERVICES is empty
    job = await job_state(store, job_id)
    assert job["status"] == "failed" and job["error_code"] == "TASK_ERROR"
    assert job["error_message"] == worker.UNAVAILABLE_MESSAGE


async def test_unknown_task_type_string_fails(
    ctx: dict[str, Any], store: JobsStore, storage: Storage
) -> None:
    job_id = await make_job(storage, store)
    await worker.run_job(ctx, job_id, "not-a-task")
    assert (await job_state(store, job_id))["error_code"] == "TASK_ERROR"


# ---------------------------------------------------------------- skips and races


async def test_job_cancelled_while_queued_is_skipped(
    ctx: dict[str, Any], store: JobsStore, storage: Storage
) -> None:
    service = fake("complete")
    ctx[worker.CTX_SERVICES] = {TaskType.COMPRESS: service}
    job_id = await make_job(storage, store)
    assert await store.try_cancel_queued(job_id)
    await worker.run_job(ctx, job_id, "compress")
    assert (await job_state(store, job_id))["status"] == "cancelled"
    assert service.instances == 0


async def test_invalid_job_id_is_ignored(ctx: dict[str, Any]) -> None:
    await worker.run_job(ctx, "../../etc/passwd", "compress")  # must not raise


async def test_late_completion_does_not_overwrite_worker_lost(
    ctx: dict[str, Any], store: JobsStore, storage: Storage
) -> None:
    async def gateway_marks_lost(job_dir: Path) -> None:
        assert await store.mark_worker_lost(job_dir.name)

    ctx[worker.CTX_SERVICES] = {TaskType.COMPRESS: fake("complete", gateway_marks_lost)}
    job_id = await make_job(storage, store)
    await worker.run_job(ctx, job_id, "compress")
    job = await job_state(store, job_id)
    assert job["status"] == "failed" and job["error_code"] == "WORKER_LOST"


@pytest.mark.parametrize("cancel_flag", [False, True])
async def test_outer_cancellation_records_terminal_state(
    ctx: dict[str, Any], store: JobsStore, storage: Storage, cancel_flag: bool
) -> None:
    started = asyncio.Event()

    async def signal_started(job_dir: Path) -> None:
        started.set()

    ctx[worker.CTX_SERVICES] = {TaskType.COMPRESS: fake("hang", signal_started)}
    job_id = await make_job(storage, store)
    task = asyncio.create_task(worker.run_job(ctx, job_id, "compress"))
    await asyncio.wait_for(started.wait(), 5)
    if cancel_flag:
        await store.set_cancel_flag(job_id)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    job = await job_state(store, job_id)
    if cancel_flag:
        assert job["status"] == "cancelled"
        assert not storage.job_dir_exists(job_id)
    else:
        assert job["status"] == "failed" and job["error_code"] == "WORKER_LOST"


# ---------------------------------------------------------------- end to end with a real child


async def test_end_to_end_with_real_child(
    ctx: dict[str, Any], store: JobsStore, storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(BACKEND_ROOT))
    ctx[worker.CTX_SERVICES] = {TaskType.COMPRESS: ProbeService}
    job_id = await make_job(storage, store, {"mode": "copy"})
    await worker.run_job(ctx, job_id, "compress")
    job = await job_state(store, job_id)
    assert job["status"] == "completed", job
    assert storage.output_path(job_id).read_bytes() == storage.input_path(job_id, INPUT_PDF).read_bytes()


async def test_end_to_end_cancel_with_real_child(
    ctx: dict[str, Any], store: JobsStore, storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(BACKEND_ROOT))
    ctx[worker.CTX_SERVICES] = {TaskType.COMPRESS: ProbeService}
    job_id = await make_job(storage, store, {"mode": "sleep", "seconds": 60})
    task = asyncio.create_task(worker.run_job(ctx, job_id, "compress"))
    pid_file = storage.job_dir(job_id) / "child.pid"
    for _ in range(300):
        if pid_file.exists():
            break
        await asyncio.sleep(0.05)
    await store.set_cancel_flag(job_id)  # what DELETE does for a processing job
    await asyncio.wait_for(task, 20)
    assert (await job_state(store, job_id))["status"] == "cancelled"
    assert not storage.job_dir_exists(job_id)


# ---------------------------------------------------------------- settings


def test_worker_settings() -> None:
    ws = worker.WorkerSettings
    settings = worker._settings
    assert [f.__name__ for f in ws.functions] == [RUN_JOB_FUNCTION]
    assert ws.max_tries == 1
    assert ws.keep_result == 0
    assert ws.allow_abort_jobs is True
    assert ws.job_timeout == settings.job_timeout_seconds + 10
    assert ws.max_jobs == settings.worker_max_jobs
    (cron_job,) = ws.cron_jobs
    assert cron_job.coroutine is worker.purge_expired_jobs
    assert cron_job.run_at_startup is True
    assert cron_job.minute == set(range(0, 60, settings.cleanup_interval_minutes))


def test_cron_minutes() -> None:
    assert worker._cron_minutes(5) == {0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55}
    assert worker._cron_minutes(90) == {0}
