from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

from redis.asyncio import Redis

from app.jobs_store import CANCEL_TTL_SECONDS, HEARTBEAT_TTL_SECONDS, JobsStore
from app.schemas import JobStatus, TaskType

TTL = 65 * 60


def _store(redis: Redis) -> JobsStore:
    return JobsStore(redis, TTL)


async def _queued(store: JobsStore) -> str:
    jid = str(uuid.uuid4())
    await store.create_queued(jid, TaskType.OCR, 123, datetime(2026, 1, 1, tzinfo=UTC))
    return jid


async def test_create_queued_sets_fields_and_ttl(redis: Redis) -> None:
    store = _store(redis)
    jid = await _queued(store)
    job = await store.get(jid)
    assert job == {
        "status": "queued",
        "task_type": "ocr",
        "created_at": "2026-01-01T00:00:00Z",
        "input_bytes": "123",
    }
    assert TTL - 5 <= await store.ttl_of(jid) <= TTL


async def test_get_missing_is_none(redis: Redis) -> None:
    assert await _store(redis).get(str(uuid.uuid4())) is None


async def test_try_start_succeeds_once(redis: Redis) -> None:
    store = _store(redis)
    jid = await _queued(store)
    assert await store.try_start(jid) is True
    assert await store.try_start(jid) is False
    job = await store.get(jid)
    assert job is not None
    assert job["status"] == "processing"
    assert job["started_at"].endswith("Z")


async def test_cancel_queued_succeeds_once(redis: Redis) -> None:
    store = _store(redis)
    jid = await _queued(store)
    assert await store.try_cancel_queued(jid) is True
    assert await store.try_cancel_queued(jid) is False
    assert await store.try_start(jid) is False
    job = await store.get(jid)
    assert job is not None and job["status"] == "cancelled"


async def test_cas_on_missing_key_does_not_create_it(redis: Redis) -> None:
    store = _store(redis)
    jid = str(uuid.uuid4())
    assert await store.cas_status(jid, JobStatus.QUEUED, JobStatus.PROCESSING) is False
    assert await store.get(jid) is None


async def test_start_and_cancel_race_has_one_winner(redis: Redis) -> None:
    store = _store(redis)
    for _ in range(20):
        jid = await _queued(store)
        started, cancelled = await asyncio.gather(store.try_start(jid), store.try_cancel_queued(jid))
        assert started != cancelled
        job = await store.get(jid)
        assert job is not None
        assert job["status"] == ("processing" if started else "cancelled")


async def test_every_write_refreshes_ttl(redis: Redis) -> None:
    store = _store(redis)
    jid = await _queued(store)
    await redis.expire(f"job:{jid}", 10)
    await store.try_start(jid)
    assert await store.ttl_of(jid) > 10
    await redis.expire(f"job:{jid}", 10)
    await store.mark_expired(jid)
    assert await store.ttl_of(jid) > 10


async def test_worker_lost_only_from_processing(redis: Redis) -> None:
    store = _store(redis)
    jid = await _queued(store)
    assert await store.mark_worker_lost(jid) is False
    await store.try_start(jid)
    assert await store.mark_worker_lost(jid) is True
    job = await store.get(jid)
    assert job is not None
    assert job["status"] == "failed" and job["error_code"] == "WORKER_LOST"


async def test_cancel_flag_and_heartbeat_ttls(redis: Redis) -> None:
    store = _store(redis)
    jid = await _queued(store)
    assert await store.is_cancel_requested(jid) is False
    await store.set_cancel_flag(jid)
    assert await store.is_cancel_requested(jid) is True
    assert CANCEL_TTL_SECONDS - 5 <= await redis.ttl(f"job:{jid}:cancel") <= CANCEL_TTL_SECONDS

    assert await store.heartbeat_alive(jid) is False
    await store.touch_heartbeat(jid)
    assert await store.heartbeat_alive(jid) is True
    assert HEARTBEAT_TTL_SECONDS - 5 <= await redis.ttl(f"job:{jid}:hb") <= HEARTBEAT_TTL_SECONDS


async def test_delete_removes_all_keys(redis: Redis) -> None:
    store = _store(redis)
    jid = await _queued(store)
    await store.set_cancel_flag(jid)
    await store.touch_heartbeat(jid)
    await store.delete(jid)
    assert await redis.exists(f"job:{jid}", f"job:{jid}:cancel", f"job:{jid}:hb") == 0
