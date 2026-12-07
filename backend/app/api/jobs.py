"""/api/v1/jobs routes (design Sections 6.1 to 6.4 and 15.5)."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, File, Form, Request, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.api.deps import (
    JobsStoreDep,
    QueueDep,
    RedisDep,
    SettingsDep,
    StorageDep,
    enforce_backpressure,
    enforce_rate_limit,
)
from app.config import Settings
from app.errors import RETRYABLE, AppError
from app.jobs_store import HEARTBEAT_TTL_SECONDS, JobsStore, iso, utcnow
from app.pdf_checks import check_pdf_openable
from app.queue import EnqueueError
from app.schemas import (
    OPTIONS_MODEL,
    ErrorCode,
    ErrorDetail,
    JobCreatedResponse,
    JobError,
    JobStatus,
    JobStatusResponse,
    TaskType,
)
from app.storage import INPUT_HTML, INPUT_PDF, Storage, parse_job_id

log = logging.getLogger("app.jobs")
router = APIRouter(prefix="/api/v1")

WORKER_LOST_AFTER_SECONDS = HEARTBEAT_TTL_SECONDS
NOT_READY_RETRY_AFTER_SECONDS = 2


# ---------------------------------------------------------------- helpers


def _parse_task_type(raw: str) -> TaskType:
    try:
        return TaskType(raw)
    except ValueError:
        raise AppError(ErrorCode.UNKNOWN_TASK_TYPE, 404, "Unknown task type.") from None


def _parse_options(task_type: TaskType, raw: str) -> dict[str, object]:
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        raise AppError(
            ErrorCode.INVALID_OPTIONS,
            422,
            "options must be a JSON object.",
            details=[ErrorDetail(loc=["options"], msg="invalid JSON")],
        ) from None
    if not isinstance(data, dict):
        raise AppError(
            ErrorCode.INVALID_OPTIONS,
            422,
            "options must be a JSON object.",
            details=[ErrorDetail(loc=["options"], msg="must be an object")],
        )
    try:
        model = OPTIONS_MODEL[task_type].model_validate(data)
    except ValidationError as exc:
        details = [
            ErrorDetail(loc=["options", *[p for p in e["loc"] if isinstance(p, str | int)]], msg=e["msg"])
            for e in exc.errors()
        ]
        first = ".".join(str(p) for p in details[0].loc) if details else "options"
        raise AppError(
            ErrorCode.INVALID_OPTIONS, 422, f"Invalid value for {first}.", details=details
        ) from None
    dumped: dict[str, object] = model.model_dump(mode="json")
    return dumped


def _parse_ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


async def _load_job(job_id: str, store: JobsStore, storage: Storage) -> dict[str, str]:
    """Return the job hash, or raise 404/410. Applies the WORKER_LOST rule (Section 7.4)."""
    job = await store.get(job_id)
    if job is None:
        if storage.job_dir_exists(job_id):
            # Redis lost the key but files remain: treat as expired; the cleanup cron removes them.
            raise AppError(ErrorCode.JOB_EXPIRED, 410, "This job has expired. Please resubmit.")
        raise AppError(ErrorCode.JOB_NOT_FOUND, 404, "Job not found.")
    if job.get("status") == JobStatus.EXPIRED:
        raise AppError(ErrorCode.JOB_EXPIRED, 410, "This job has expired. Please resubmit.")
    if job.get("status") == JobStatus.PROCESSING and not await store.heartbeat_alive(job_id):
        started = _parse_ts(job.get("started_at")) or _parse_ts(job.get("created_at"))
        if started is not None and (utcnow() - started).total_seconds() > WORKER_LOST_AFTER_SECONDS:
            await store.mark_worker_lost(job_id)
            job = await store.get(job_id) or job
    return job


def _status_response(job_id: str, job: dict[str, str], settings: Settings) -> JobStatusResponse:
    status = JobStatus(job["status"])
    created_at = _parse_ts(job.get("created_at")) or utcnow()
    error: JobError | None = None
    if status == JobStatus.FAILED:
        code = ErrorCode(job.get("error_code", ErrorCode.TASK_ERROR))
        error = JobError(
            code=code,
            message=job.get("error_message", "The job failed."),
            retryable=code in RETRYABLE,
        )
    completed = status == JobStatus.COMPLETED
    return JobStatusResponse(
        job_id=job_id,
        task_type=TaskType(job["task_type"]),
        status=status,
        created_at=created_at,
        started_at=_parse_ts(job.get("started_at")),
        finished_at=_parse_ts(job.get("finished_at")),
        expires_at=created_at + timedelta(minutes=settings.job_ttl_minutes),
        result_url=f"/api/v1/jobs/{job_id}/result" if completed else None,
        output_bytes=int(job["output_bytes"]) if completed and job.get("output_bytes") else None,
        note=job.get("note") if completed else None,
        error=error,
    )


# ---------------------------------------------------------------- routes


@router.post("/jobs/{task_type}", status_code=202, response_model=JobCreatedResponse)
async def create_job(
    task_type: str,  # str, not TaskType, so unknown values return 404 UNKNOWN_TASK_TYPE
    request: Request,
    response: Response,
    settings: SettingsDep,
    redis: RedisDep,
    store: JobsStoreDep,
    queue: QueueDep,
    storage: StorageDep,
    file: Annotated[UploadFile, File()],
    options: Annotated[str, Form()] = "{}",
) -> JobCreatedResponse:
    # Cheap checks first (design decision D1), before anything is written to the job directory.
    task = _parse_task_type(task_type)
    validated_options = _parse_options(task, options)
    await enforce_rate_limit(request, settings, redis)
    await enforce_backpressure(settings, queue, storage)

    job_id = str(uuid.uuid4())
    input_name = INPUT_HTML if task == TaskType.HTML_TO_PDF else INPUT_PDF
    storage.create_job_dir(job_id)
    registered = False
    try:
        input_bytes = await storage.stream_upload(job_id, input_name, file, settings.max_upload_bytes)
        input_path = storage.input_path(job_id, input_name)
        if task == TaskType.HTML_TO_PDF:
            if not await run_in_threadpool(storage.is_utf8_text, input_path):
                raise AppError(ErrorCode.INVALID_FILE_TYPE, 415, "The file must be UTF-8 encoded HTML.")
        else:
            if not storage.has_pdf_magic(input_path):
                raise AppError(ErrorCode.INVALID_FILE_TYPE, 415, "The file is not a PDF.")
            await run_in_threadpool(check_pdf_openable, input_path)

        created_at = utcnow()
        storage.write_options(job_id, validated_options)
        storage.write_meta(
            job_id, {"created_at": iso(created_at), "task_type": task.value, "input_bytes": input_bytes}
        )
        await store.create_queued(job_id, task, input_bytes, created_at)
        registered = True
        try:
            await queue.enqueue(job_id, task.value)
        except EnqueueError:
            raise AppError(
                ErrorCode.ENQUEUE_FAILED, 503, "The job could not be queued. Please try again."
            ) from None
    except BaseException:
        if registered:
            await store.delete(job_id)
        storage.trash_and_delete(job_id)
        raise
    finally:
        await file.close()

    log.info("job submitted", extra={"job_id": job_id, "task_type": task.value, "input_bytes": input_bytes})
    response.headers["Location"] = f"/api/v1/jobs/{job_id}"
    response.headers["Retry-After"] = "1"
    return JobCreatedResponse(job_id=job_id)


@router.get("/jobs/{job_id}", response_model=JobStatusResponse)
async def get_job(
    job_id: str, settings: SettingsDep, store: JobsStoreDep, storage: StorageDep
) -> JobStatusResponse:
    jid = parse_job_id(job_id)
    job = await _load_job(jid, store, storage)
    return _status_response(jid, job, settings)


@router.get("/jobs/{job_id}/result", response_class=FileResponse)
async def get_result(job_id: str, store: JobsStoreDep, storage: StorageDep) -> FileResponse:
    jid = parse_job_id(job_id)
    job = await _load_job(jid, store, storage)
    status = JobStatus(job["status"])
    if status in (JobStatus.QUEUED, JobStatus.PROCESSING):
        raise AppError(
            ErrorCode.JOB_NOT_READY,
            409,
            "The job is not finished yet.",
            headers={"Retry-After": str(NOT_READY_RETRY_AFTER_SECONDS)},
        )
    if status == JobStatus.FAILED:
        code = job.get("error_code", ErrorCode.TASK_ERROR.value)
        raise AppError(
            ErrorCode.JOB_FAILED,
            409,
            job.get("error_message", "The job failed."),
            details=[ErrorDetail(loc=["error", "code"], msg=code)],
        )
    if status == JobStatus.CANCELLED:
        raise AppError(ErrorCode.JOB_CANCELLED, 409, "The job was cancelled.")
    path = storage.output_path(jid)
    if not path.is_file():
        raise AppError(ErrorCode.JOB_EXPIRED, 410, "This job has expired. Please resubmit.")
    return FileResponse(path, media_type="application/pdf", filename="result.pdf")


@router.delete("/jobs/{job_id}", status_code=204)
async def delete_job(job_id: str, store: JobsStoreDep, queue: QueueDep, storage: StorageDep) -> Response:
    jid = parse_job_id(job_id)
    job = await store.get(jid)
    if job is None:
        if not storage.trash_and_delete(jid):
            raise AppError(ErrorCode.JOB_NOT_FOUND, 404, "Job not found.")
        return Response(status_code=204)

    if job.get("status") == JobStatus.QUEUED:
        if await store.try_cancel_queued(jid):
            await queue.abort(jid)
            storage.trash_and_delete(jid)
            log.info("job cancelled", extra={"job_id": jid, "status": "queued"})
            return Response(status_code=204)
        # Lost the race: a worker started it. Re-read and fall through.
        job = await store.get(jid) or job

    status = job.get("status")
    if status == JobStatus.PROCESSING:
        await store.set_cancel_flag(jid)
        log.info("cancel requested", extra={"job_id": jid, "status": "processing"})
    elif status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
        storage.trash_and_delete(jid)
        await store.mark_expired(jid)
    elif status == JobStatus.EXPIRED:
        storage.trash_and_delete(jid)
    return Response(status_code=204)
