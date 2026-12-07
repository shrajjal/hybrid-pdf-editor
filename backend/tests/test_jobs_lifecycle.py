"""Status, result, and DELETE routes. The worker is stubbed by writing Redis state and files directly."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from redis.asyncio import Redis

from app.jobs_store import JobsStore, iso, utcnow
from app.storage import Storage
from tests.conftest import FakeQueue
from tests.pdfs import make_pdf
from tests.test_jobs_create import submit

RESULT_PDF = make_pdf(pages=1, text="result")


async def new_job(client: httpx.AsyncClient, task: str = "ocr") -> str:
    r = await submit(client, task)
    assert r.status_code == 202, r.text
    job_id: str = r.json()["job_id"]
    return job_id


async def complete(store: JobsStore, storage: Storage, job_id: str, note: str | None = None) -> None:
    assert await store.try_start(job_id)
    (storage.job_dir(job_id) / "output.pdf").write_bytes(RESULT_PDF)
    await store.set_fields(
        job_id,
        {"status": "completed", "finished_at": iso(utcnow()), "output_bytes": len(RESULT_PDF), "note": note},
    )


async def fail(store: JobsStore, job_id: str, code: str = "TIMEOUT") -> None:
    assert await store.try_start(job_id)
    await store.set_fields(
        job_id,
        {
            "status": "failed",
            "finished_at": iso(utcnow()),
            "error_code": code,
            "error_message": "Took too long.",
        },
    )


def err_code(r: httpx.Response) -> str:
    code: str = r.json()["error"]["code"]
    return code


# ---------------------------------------------------------------- GET /jobs/{id}


@pytest.mark.parametrize("bad", ["nope", str(uuid.uuid1()), "00000000-0000-0000-0000-000000000000", "a.b"])
async def test_status_invalid_id(client: httpx.AsyncClient, bad: str) -> None:
    for path in (f"/api/v1/jobs/{bad}", f"/api/v1/jobs/{bad}/result"):
        r = await client.get(path)
        assert r.status_code == 400 and err_code(r) == "INVALID_JOB_ID", path
    r = await client.delete(f"/api/v1/jobs/{bad}")
    assert r.status_code == 400 and err_code(r) == "INVALID_JOB_ID"  # D4


async def test_status_unknown_is_404(client: httpx.AsyncClient) -> None:
    r = await client.get(f"/api/v1/jobs/{uuid.uuid4()}")
    assert r.status_code == 404 and err_code(r) == "JOB_NOT_FOUND"


async def test_status_queued(client: httpx.AsyncClient) -> None:
    job_id = await new_job(client)
    r = await client.get(f"/api/v1/jobs/{job_id}")
    assert r.status_code == 200
    assert r.headers["Cache-Control"] == "no-store"
    body = r.json()
    assert body["job_id"] == job_id
    assert body["task_type"] == "ocr"
    assert body["status"] == "queued"
    assert body["started_at"] is None and body["result_url"] is None and body["error"] is None
    created = datetime.fromisoformat(body["created_at"])
    assert datetime.fromisoformat(body["expires_at"]) - created == timedelta(minutes=60)


async def test_status_completed(client: httpx.AsyncClient, jobs_store: JobsStore, storage: Storage) -> None:
    job_id = await new_job(client, "compress")
    await complete(jobs_store, storage, job_id, note="no_gain")
    body = (await client.get(f"/api/v1/jobs/{job_id}")).json()
    assert body["status"] == "completed"
    assert body["result_url"] == f"/api/v1/jobs/{job_id}/result"
    assert body["output_bytes"] == len(RESULT_PDF)
    assert body["note"] == "no_gain"
    assert body["started_at"] and body["finished_at"]


async def test_status_failed(client: httpx.AsyncClient, jobs_store: JobsStore) -> None:
    job_id = await new_job(client)
    await fail(jobs_store, job_id, "TIMEOUT")
    body = (await client.get(f"/api/v1/jobs/{job_id}")).json()
    assert body["status"] == "failed"
    assert body["error"] == {"code": "TIMEOUT", "message": "Took too long.", "retryable": False}
    assert body["result_url"] is None


async def test_status_key_gone_but_dir_present_is_410(client: httpx.AsyncClient, redis: Redis) -> None:
    job_id = await new_job(client)
    await redis.delete(f"job:{job_id}")
    r = await client.get(f"/api/v1/jobs/{job_id}")
    assert r.status_code == 410 and err_code(r) == "JOB_EXPIRED"


async def test_status_expired_is_410(client: httpx.AsyncClient, jobs_store: JobsStore) -> None:
    job_id = await new_job(client)
    await jobs_store.mark_expired(job_id)
    r = await client.get(f"/api/v1/jobs/{job_id}")
    assert r.status_code == 410 and err_code(r) == "JOB_EXPIRED"


async def _processing_since(store: JobsStore, job_id: str, seconds_ago: int) -> None:
    assert await store.try_start(job_id)
    started = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    await store.set_fields(job_id, {"started_at": iso(started)})


async def test_worker_lost_detected(client: httpx.AsyncClient, jobs_store: JobsStore) -> None:
    job_id = await new_job(client)
    await _processing_since(jobs_store, job_id, 31)
    body = (await client.get(f"/api/v1/jobs/{job_id}")).json()
    assert body["status"] == "failed"
    assert body["error"]["code"] == "WORKER_LOST"
    assert body["error"]["retryable"] is True


@pytest.mark.parametrize(("seconds_ago", "heartbeat"), [(29, False), (300, True)])
async def test_worker_not_lost(
    client: httpx.AsyncClient, jobs_store: JobsStore, seconds_ago: int, heartbeat: bool
) -> None:
    job_id = await new_job(client)
    await _processing_since(jobs_store, job_id, seconds_ago)
    if heartbeat:
        await jobs_store.touch_heartbeat(job_id)
    body = (await client.get(f"/api/v1/jobs/{job_id}")).json()
    assert body["status"] == "processing"


# ---------------------------------------------------------------- GET /jobs/{id}/result


async def test_result_not_ready(client: httpx.AsyncClient, jobs_store: JobsStore) -> None:
    job_id = await new_job(client)
    r = await client.get(f"/api/v1/jobs/{job_id}/result")
    assert r.status_code == 409 and err_code(r) == "JOB_NOT_READY"
    assert r.json()["error"]["retryable"] is True
    assert r.headers["Retry-After"] == "2"

    await jobs_store.try_start(job_id)
    await jobs_store.touch_heartbeat(job_id)
    r = await client.get(f"/api/v1/jobs/{job_id}/result")
    assert r.status_code == 409 and err_code(r) == "JOB_NOT_READY"


async def test_result_failed(client: httpx.AsyncClient, jobs_store: JobsStore) -> None:
    job_id = await new_job(client)
    await fail(jobs_store, job_id, "OUT_OF_MEMORY")
    r = await client.get(f"/api/v1/jobs/{job_id}/result")
    assert r.status_code == 409 and err_code(r) == "JOB_FAILED"
    assert r.json()["error"]["details"] == [{"loc": ["error", "code"], "msg": "OUT_OF_MEMORY"}]


async def test_result_cancelled(client: httpx.AsyncClient, jobs_store: JobsStore) -> None:
    job_id = await new_job(client)
    assert await jobs_store.try_cancel_queued(job_id)
    r = await client.get(f"/api/v1/jobs/{job_id}/result")
    assert r.status_code == 409 and err_code(r) == "JOB_CANCELLED"


async def test_result_download(client: httpx.AsyncClient, jobs_store: JobsStore, storage: Storage) -> None:
    job_id = await new_job(client)
    await complete(jobs_store, storage, job_id)
    r = await client.get(f"/api/v1/jobs/{job_id}/result")
    assert r.status_code == 200
    assert r.content == RESULT_PDF
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == 'attachment; filename="result.pdf"'
    assert r.headers["content-length"] == str(len(RESULT_PDF))
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["accept-ranges"] == "bytes"


async def test_result_range_request(
    client: httpx.AsyncClient, jobs_store: JobsStore, storage: Storage
) -> None:
    job_id = await new_job(client)
    await complete(jobs_store, storage, job_id)
    r = await client.get(f"/api/v1/jobs/{job_id}/result", headers={"Range": "bytes=0-4"})
    assert r.status_code == 206
    assert r.content == b"%PDF-"
    assert r.headers["content-range"] == f"bytes 0-4/{len(RESULT_PDF)}"


async def test_result_downloadable_twice(
    client: httpx.AsyncClient, jobs_store: JobsStore, storage: Storage
) -> None:
    job_id = await new_job(client)
    await complete(jobs_store, storage, job_id)
    for _ in range(2):
        assert (await client.get(f"/api/v1/jobs/{job_id}/result")).status_code == 200


async def test_result_file_missing_is_410(
    client: httpx.AsyncClient, jobs_store: JobsStore, storage: Storage
) -> None:
    job_id = await new_job(client)
    await complete(jobs_store, storage, job_id)
    (storage.job_dir(job_id) / "output.pdf").unlink()
    r = await client.get(f"/api/v1/jobs/{job_id}/result")
    assert r.status_code == 410 and err_code(r) == "JOB_EXPIRED"


async def test_result_unknown_is_404(client: httpx.AsyncClient) -> None:
    r = await client.get(f"/api/v1/jobs/{uuid.uuid4()}/result")
    assert r.status_code == 404 and err_code(r) == "JOB_NOT_FOUND"


# ---------------------------------------------------------------- DELETE /jobs/{id}


async def test_delete_queued(
    client: httpx.AsyncClient, jobs_store: JobsStore, storage: Storage, fake_queue: FakeQueue
) -> None:
    job_id = await new_job(client)
    r = await client.delete(f"/api/v1/jobs/{job_id}")
    assert r.status_code == 204 and r.content == b""
    assert fake_queue.aborted == [job_id]
    assert not storage.job_dir_exists(job_id)
    job = await jobs_store.get(job_id)
    assert job is not None and job["status"] == "cancelled"
    assert await jobs_store.try_start(job_id) is False  # a worker arriving later skips it
    assert (await client.get(f"/api/v1/jobs/{job_id}")).json()["status"] == "cancelled"


async def test_delete_processing_sets_cancel_flag(
    client: httpx.AsyncClient, jobs_store: JobsStore, storage: Storage, redis: Redis
) -> None:
    job_id = await new_job(client)
    await jobs_store.try_start(job_id)
    r = await client.delete(f"/api/v1/jobs/{job_id}")
    assert r.status_code == 204
    assert await jobs_store.is_cancel_requested(job_id)
    assert 9 * 60 < await redis.ttl(f"job:{job_id}:cancel") <= 10 * 60
    assert storage.job_dir_exists(job_id)  # the worker owns cleanup of a running job
    job = await jobs_store.get(job_id)
    assert job is not None and job["status"] == "processing"


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
async def test_delete_terminal_expires(
    client: httpx.AsyncClient, jobs_store: JobsStore, storage: Storage, terminal: str
) -> None:
    job_id = await new_job(client)
    if terminal == "completed":
        await complete(jobs_store, storage, job_id)
    elif terminal == "failed":
        await fail(jobs_store, job_id)
    else:
        assert await jobs_store.try_cancel_queued(job_id)
    r = await client.delete(f"/api/v1/jobs/{job_id}")
    assert r.status_code == 204
    assert not storage.job_dir_exists(job_id)
    job = await jobs_store.get(job_id)
    assert job is not None and job["status"] == "expired"
    r = await client.get(f"/api/v1/jobs/{job_id}/result")
    assert r.status_code == 410 and err_code(r) == "JOB_EXPIRED"


async def test_delete_is_idempotent(
    client: httpx.AsyncClient, jobs_store: JobsStore, storage: Storage
) -> None:
    job_id = await new_job(client)
    await complete(jobs_store, storage, job_id)
    for _ in range(3):
        assert (await client.delete(f"/api/v1/jobs/{job_id}")).status_code == 204


async def test_delete_unknown_is_404(client: httpx.AsyncClient) -> None:
    r = await client.delete(f"/api/v1/jobs/{uuid.uuid4()}")
    assert r.status_code == 404 and err_code(r) == "JOB_NOT_FOUND"


async def test_delete_orphan_directory(client: httpx.AsyncClient, redis: Redis, storage: Storage) -> None:
    job_id = await new_job(client)
    await redis.delete(f"job:{job_id}")
    assert (await client.delete(f"/api/v1/jobs/{job_id}")).status_code == 204
    assert not storage.job_dir_exists(job_id)
    assert (await client.delete(f"/api/v1/jobs/{job_id}")).status_code == 404


async def test_delete_queued_loses_race_to_worker(
    client: httpx.AsyncClient, jobs_store: JobsStore, storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await new_job(client)
    real_cancel = jobs_store.try_cancel_queued

    async def worker_wins_first(jid: str) -> bool:
        assert await jobs_store.try_start(jid)  # the worker grabs it between our read and our CAS
        return await real_cancel(jid)

    monkeypatch.setattr(jobs_store, "try_cancel_queued", worker_wins_first)
    r = await client.delete(f"/api/v1/jobs/{job_id}")
    assert r.status_code == 204
    assert await jobs_store.is_cancel_requested(job_id)
    assert storage.job_dir_exists(job_id)
    job = await jobs_store.get(job_id)
    assert job is not None and job["status"] == "processing"
