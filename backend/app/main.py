"""FastAPI app factory: middleware, exception handlers, routers, and shared clients."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis

from app.api import health, jobs
from app.config import Settings, get_settings
from app.errors import install_exception_handlers
from app.jobs_store import JobsStore
from app.logging_config import configure_logging
from app.middleware import REQUEST_ID_HEADER, BodySizeLimitMiddleware, NoStoreMiddleware, RequestIdMiddleware
from app.queue import ArqQueue, JobQueue
from app.storage import Storage


def create_app(
    settings: Settings | None = None,
    *,
    redis: Redis | None = None,
    queue: JobQueue | None = None,
) -> FastAPI:
    """Build the app. Tests pass `redis` and `queue` fakes; otherwise the lifespan creates real ones."""
    settings = settings or get_settings()
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.storage.ensure_layout()
        owned_redis: Redis | None = None
        owned_pool: ArqRedis | None = None
        if getattr(app.state, "redis", None) is None:
            owned_redis = Redis.from_url(settings.redis_url, decode_responses=True)
            _attach_redis(app, owned_redis, settings)
        if getattr(app.state, "queue", None) is None:
            owned_pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
            app.state.queue = ArqQueue(owned_pool)
        try:
            yield
        finally:
            if owned_pool is not None:
                await owned_pool.aclose()
            if owned_redis is not None:
                await owned_redis.aclose()

    app = FastAPI(title="Hybrid PDF Editor API", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.storage = Storage(settings.storage_dir)
    app.state.redis = None
    app.state.queue = queue
    if redis is not None:
        _attach_redis(app, redis, settings)

    # Starlette wraps in reverse order of registration: the last one added is outermost.
    # Effective order, outer to inner: RequestId -> BodySizeLimit -> CORS -> NoStore -> routes.
    app.add_middleware(NoStoreMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", REQUEST_ID_HEADER],
        expose_headers=[REQUEST_ID_HEADER, "Location", "Retry-After", "Content-Disposition"],
    )
    app.add_middleware(BodySizeLimitMiddleware, limit_bytes=settings.request_size_limit_bytes)
    app.add_middleware(RequestIdMiddleware)

    install_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(jobs.router)
    return app


def _attach_redis(app: FastAPI, redis: Redis, settings: Settings) -> None:
    app.state.redis = redis
    app.state.jobs_store = JobsStore(redis, settings.redis_job_ttl_seconds)


app = create_app()
