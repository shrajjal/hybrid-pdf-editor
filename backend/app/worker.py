"""ARQ worker. M0 placeholder: registers a no-op so the process can start. `run_job` arrives in M3."""

import os
from typing import Any

from arq.connections import RedisSettings


async def ping(ctx: dict[str, Any]) -> str:
    return "pong"


class WorkerSettings:
    functions = [ping]
    redis_settings = RedisSettings.from_dsn(os.environ.get("REDIS_URL", "redis://localhost:6379/0"))
    max_tries = 1
    keep_result = 0
