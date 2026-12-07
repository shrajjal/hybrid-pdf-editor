"""FastAPI dependencies: shared clients from app.state, rate limiting, and backpressure."""

from __future__ import annotations

import time
from typing import Annotated

from fastapi import Depends, Request
from redis.asyncio import Redis

from app.config import Settings
from app.errors import AppError
from app.jobs_store import JobsStore
from app.queue import JobQueue
from app.schemas import ErrorCode
from app.storage import Storage

QUEUE_FULL_RETRY_AFTER_SECONDS = 5


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_redis(request: Request) -> Redis:
    redis: Redis = request.app.state.redis
    return redis


def get_jobs_store(request: Request) -> JobsStore:
    store: JobsStore = request.app.state.jobs_store
    return store


def get_queue(request: Request) -> JobQueue:
    queue: JobQueue = request.app.state.queue
    return queue


def get_storage(request: Request) -> Storage:
    storage: Storage = request.app.state.storage
    return storage


SettingsDep = Annotated[Settings, Depends(get_settings)]
RedisDep = Annotated[Redis, Depends(get_redis)]
JobsStoreDep = Annotated[JobsStore, Depends(get_jobs_store)]
QueueDep = Annotated[JobQueue, Depends(get_queue)]
StorageDep = Annotated[Storage, Depends(get_storage)]


def rate_limit_key(ip: str, epoch_minute: int) -> str:
    return f"ratelimit:{ip}:{epoch_minute}"


async def enforce_rate_limit(request: Request, settings: Settings, redis: Redis) -> None:
    """Fixed one-minute window per socket peer address. X-Forwarded-For is not trusted (v1)."""
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    epoch_minute = int(now // 60)
    key = rate_limit_key(ip, epoch_minute)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(key)
        pipe.expire(key, 60)
        count, _ = await pipe.execute()
    if int(count) > settings.rate_limit_per_minute:
        retry_after = max(1, 60 - int(now % 60))
        raise AppError(
            ErrorCode.RATE_LIMITED,
            429,
            "Too many job submissions. Please wait and try again.",
            headers={"Retry-After": str(retry_after)},
        )


async def enforce_backpressure(settings: Settings, queue: JobQueue, storage: Storage) -> None:
    retry = {"Retry-After": str(QUEUE_FULL_RETRY_AFTER_SECONDS)}
    if await queue.depth() >= settings.max_queue_depth:
        raise AppError(
            ErrorCode.QUEUE_FULL, 503, "The server is busy. Please try again shortly.", headers=retry
        )
    if storage.disk_free_bytes() < settings.min_free_disk_bytes:
        raise AppError(
            ErrorCode.QUEUE_FULL, 503, "Server storage full. Please try again later.", headers=retry
        )
