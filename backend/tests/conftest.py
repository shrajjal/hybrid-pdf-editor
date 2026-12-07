"""Shared fixtures: temp storage, fakeredis (with Lua), a fake ARQ queue, and an HTTP client."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import fakeredis
import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis

from app.config import Settings
from app.jobs_store import JobsStore
from app.main import create_app
from app.storage import Storage


class FakeQueue:
    """Stands in for ARQ: records calls, can simulate failure and a given depth."""

    def __init__(self) -> None:
        self.enqueued: list[tuple[str, str]] = []
        self.aborted: list[str] = []
        self.fail_enqueue = False
        self.fixed_depth: int | None = None

    async def enqueue(self, job_id: str, task_type: str) -> None:
        from app.queue import EnqueueError

        if self.fail_enqueue:
            raise EnqueueError("simulated")
        self.enqueued.append((job_id, task_type))

    async def abort(self, job_id: str) -> None:
        self.aborted.append(job_id)

    async def depth(self) -> int:
        return len(self.enqueued) if self.fixed_depth is None else self.fixed_depth


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        storage_dir=tmp_path / "storage",
        redis_url="redis://unused:6379/0",
        max_upload_mb=2,
        min_free_disk_mb=0,
        rate_limit_per_minute=1000,
        max_queue_depth=50,
        cors_origins=["http://localhost:5173"],
    )


@pytest.fixture
async def redis() -> AsyncIterator[Redis]:
    server = fakeredis.FakeServer()
    client = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
def fake_queue() -> FakeQueue:
    return FakeQueue()


@pytest.fixture
def app(settings: Settings, redis: Redis, fake_queue: FakeQueue) -> FastAPI:
    application = create_app(settings, redis=redis, queue=fake_queue)
    application.state.storage.ensure_layout()
    return application


@pytest.fixture
def storage(app: FastAPI) -> Storage:
    s: Storage = app.state.storage
    return s


@pytest.fixture
def jobs_store(app: FastAPI) -> JobsStore:
    s: JobsStore = app.state.jobs_store
    return s


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c
