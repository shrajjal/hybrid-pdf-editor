"""TTL purge (design Section 5.6) with backdated meta.json and directory mtimes."""

from __future__ import annotations

import os
import uuid
from datetime import timedelta
from typing import Any

import pytest
from redis.asyncio import Redis

from app import worker
from app.cleanup import TRASH_MIN_AGE_SECONDS, purge_expired
from app.config import Settings
from app.jobs_store import JobsStore, iso, job_key, utcnow
from app.storage import Storage
from tests.probe import make_job

TTL_MINUTES = 60
OLD = timedelta(minutes=TTL_MINUTES + 1)


@pytest.fixture
def storage(settings: Settings) -> Storage:
    s = Storage(settings.storage_dir)
    s.ensure_layout()
    return s


@pytest.fixture
def store(redis: Redis, settings: Settings) -> JobsStore:
    return JobsStore(redis, settings.redis_job_ttl_seconds)


def backdate(path: os.PathLike[str] | str, age: timedelta) -> None:
    ts = (utcnow() - age).timestamp()
    os.utime(path, (ts, ts))


async def old_job(storage: Storage, store: JobsStore, **kwargs: Any) -> str:
    return await make_job(storage, store, created_at=utcnow() - OLD, **kwargs)


async def status_of(store: JobsStore, job_id: str) -> str | None:
    job = await store.get(job_id)
    return job["status"] if job else None


# ---------------------------------------------------------------- age rules


async def test_purges_old_terminal_job(storage: Storage, store: JobsStore) -> None:
    job_id = await old_job(storage, store)
    assert await store.try_start(job_id)
    assert await store.finish_completed(job_id, 10)
    report = await purge_expired(storage, store, TTL_MINUTES)
    assert report.purged == 1
    assert not storage.job_dir_exists(job_id)
    assert await status_of(store, job_id) == "expired"


async def test_keeps_young_job(storage: Storage, store: JobsStore) -> None:
    job_id = await make_job(storage, store, created_at=utcnow() - timedelta(minutes=TTL_MINUTES - 1))
    report = await purge_expired(storage, store, TTL_MINUTES)
    assert report.purged == 0
    assert storage.job_dir_exists(job_id)
    assert await status_of(store, job_id) == "queued"


async def test_skips_processing_job(storage: Storage, store: JobsStore) -> None:
    job_id = await old_job(storage, store)
    assert await store.try_start(job_id)
    report = await purge_expired(storage, store, TTL_MINUTES)
    assert report.skipped_active == 1 and report.purged == 0
    assert storage.job_dir_exists(job_id)
    assert await status_of(store, job_id) == "processing"


async def test_old_queued_job_is_expired_and_worker_skips_it(storage: Storage, store: JobsStore) -> None:
    job_id = await old_job(storage, store)
    await purge_expired(storage, store, TTL_MINUTES)
    assert not storage.job_dir_exists(job_id)
    assert await status_of(store, job_id) == "expired"
    assert await store.try_start(job_id) is False


async def test_orphan_without_meta_uses_mtime(storage: Storage, store: JobsStore, redis: Redis) -> None:
    old_orphan = str(uuid.uuid4())
    young_orphan = str(uuid.uuid4())
    for job_id in (old_orphan, young_orphan):
        storage.create_job_dir(job_id)
        (storage.job_dir(job_id) / "input.pdf.tmp").write_bytes(b"%PDF-partial")
    backdate(storage.job_dir(old_orphan), OLD)

    report = await purge_expired(storage, store, TTL_MINUTES)
    assert report.purged == 1
    assert not storage.job_dir_exists(old_orphan)
    assert storage.job_dir_exists(young_orphan)
    assert not await redis.exists(job_key(old_orphan))  # no Redis key is invented for orphans


async def test_unparseable_meta_falls_back_to_mtime(storage: Storage, store: JobsStore) -> None:
    job_id = await make_job(storage, store)
    storage.write_meta(job_id, {"created_at": "yesterday-ish"})
    backdate(storage.job_dir(job_id), OLD)
    await purge_expired(storage, store, TTL_MINUTES)
    assert not storage.job_dir_exists(job_id)


async def test_key_missing_old_directory_is_removed(storage: Storage, store: JobsStore, redis: Redis) -> None:
    job_id = await old_job(storage, store)
    await redis.delete(job_key(job_id))
    report = await purge_expired(storage, store, TTL_MINUTES)
    assert report.purged == 1
    assert not storage.job_dir_exists(job_id)
    assert not await redis.exists(job_key(job_id))


async def test_non_job_entries_are_left_alone(storage: Storage, store: JobsStore) -> None:
    stray_dir = storage.jobs_root / "not-a-uuid"
    stray_dir.mkdir()
    stray_file = storage.jobs_root / ".gitkeep"
    stray_file.write_text("")
    upper = storage.jobs_root / str(uuid.uuid4()).upper()
    upper.mkdir()
    for p in (stray_dir, stray_file, upper):
        backdate(p, OLD)
    report = await purge_expired(storage, store, TTL_MINUTES)
    assert report.purged == 0
    assert stray_dir.exists() and stray_file.exists() and upper.exists()


async def test_reference_time_prefers_meta(storage: Storage, store: JobsStore) -> None:
    created = utcnow() - timedelta(minutes=5)
    job_id = await make_job(storage, store, created_at=created)
    backdate(storage.job_dir(job_id), OLD)  # meta wins over an old mtime
    reference = storage.job_reference_time(job_id)
    assert reference is not None
    assert iso(reference) == iso(created)


# ---------------------------------------------------------------- trash


async def test_old_trash_leftovers_are_removed(storage: Storage, store: JobsStore) -> None:
    old_entry = storage.trash_root / "leftover-old"
    old_entry.mkdir()
    (old_entry / "output.pdf").write_bytes(b"%PDF-")
    young_entry = storage.trash_root / "leftover-young"
    young_entry.mkdir()
    backdate(old_entry, timedelta(seconds=TRASH_MIN_AGE_SECONDS + 60))
    report = await purge_expired(storage, store, TTL_MINUTES)
    assert report.trash_removed == 1
    assert not old_entry.exists()
    assert young_entry.exists()


# ---------------------------------------------------------------- cron wrapper


async def test_cron_wrapper_uses_worker_ctx(settings: Settings, storage: Storage, store: JobsStore) -> None:
    job_id = await old_job(storage, store)
    ctx = {worker.CTX_SETTINGS: settings, worker.CTX_STORAGE: storage, worker.CTX_JOBS_STORE: store}
    await worker.purge_expired_jobs(ctx)
    assert not storage.job_dir_exists(job_id)
