"""Redis job state (design Sections 5.5 and 15.4).

| Key               | Type   | TTL                              |
|-------------------|--------|----------------------------------|
| job:{id}          | hash   | JOB_TTL_MINUTES + 5, every write |
| job:{id}:cancel   | string | 10 min                           |
| job:{id}:hb       | string | 30 s, refreshed by the worker    |
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from redis.asyncio import Redis

from app.schemas import ErrorCode, JobStatus, TaskType

CANCEL_TTL_SECONDS = 10 * 60
HEARTBEAT_TTL_SECONDS = 30

# KEYS[1] = job hash; ARGV[1] = expected status; ARGV[2] = ttl seconds; ARGV[3..] = field/value pairs.
# Returns 1 when the status matched and the fields were written, else 0.
_CAS_LUA = """
local current = redis.call('HGET', KEYS[1], 'status')
if current ~= ARGV[1] then
  return 0
end
for i = 3, #ARGV, 2 do
  redis.call('HSET', KEYS[1], ARGV[i], ARGV[i + 1])
end
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
return 1
"""


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def job_key(job_id: str) -> str:
    return f"job:{job_id}"


def cancel_key(job_id: str) -> str:
    return f"job:{job_id}:cancel"


def heartbeat_key(job_id: str) -> str:
    return f"job:{job_id}:hb"


class JobsStore:
    def __init__(self, redis: Redis, job_ttl_seconds: int) -> None:
        self.redis = redis
        self.ttl = job_ttl_seconds
        self._cas = redis.register_script(_CAS_LUA)

    # ------------------------------------------------------------ reads

    async def get(self, job_id: str) -> dict[str, str] | None:
        data = await self.redis.hgetall(job_key(job_id))  # type: ignore[misc]
        return cast(dict[str, str], data) if data else None

    async def ttl_of(self, job_id: str) -> int:
        return int(await self.redis.ttl(job_key(job_id)))

    # ------------------------------------------------------------ writes

    async def set_fields(self, job_id: str, fields: dict[str, Any]) -> None:
        """Unconditional write plus TTL refresh."""
        key = job_key(job_id)
        clean = {k: str(v) for k, v in fields.items() if v is not None}
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.hset(key, mapping=clean)
            pipe.expire(key, self.ttl)
            await pipe.execute()

    async def create_queued(
        self, job_id: str, task_type: TaskType, input_bytes: int, created_at: datetime
    ) -> None:
        await self.set_fields(
            job_id,
            {
                "status": JobStatus.QUEUED.value,
                "task_type": task_type.value,
                "created_at": iso(created_at),
                "input_bytes": input_bytes,
            },
        )

    async def delete(self, job_id: str) -> None:
        await self.redis.delete(job_key(job_id), cancel_key(job_id), heartbeat_key(job_id))

    async def cas_status(
        self, job_id: str, expected: JobStatus, new: JobStatus, extra: dict[str, Any] | None = None
    ) -> bool:
        """Atomically set `status = new` (plus `extra` fields) only if it currently equals `expected`."""
        args: list[str] = [expected.value, str(self.ttl), "status", new.value]
        for k, v in (extra or {}).items():
            if v is not None:
                args += [k, str(v)]
        result = await self._cas(keys=[job_key(job_id)], args=args)
        return int(result) == 1

    async def try_start(self, job_id: str) -> bool:
        """queued -> processing. Used by the worker (M3)."""
        return await self.cas_status(
            job_id, JobStatus.QUEUED, JobStatus.PROCESSING, {"started_at": iso(utcnow())}
        )

    async def try_cancel_queued(self, job_id: str) -> bool:
        """queued -> cancelled. Used by DELETE; loses cleanly if a worker started the job first."""
        return await self.cas_status(
            job_id, JobStatus.QUEUED, JobStatus.CANCELLED, {"finished_at": iso(utcnow())}
        )

    async def mark_worker_lost(self, job_id: str) -> bool:
        return await self.cas_status(
            job_id,
            JobStatus.PROCESSING,
            JobStatus.FAILED,
            {
                "finished_at": iso(utcnow()),
                "error_code": ErrorCode.WORKER_LOST.value,
                "error_message": "The worker stopped while processing this job. Please resubmit.",
            },
        )

    async def mark_expired(self, job_id: str) -> None:
        await self.set_fields(job_id, {"status": JobStatus.EXPIRED.value})

    # ------------------------------------------------------------ cancel flag and heartbeat

    async def set_cancel_flag(self, job_id: str) -> None:
        await self.redis.set(cancel_key(job_id), "1", ex=CANCEL_TTL_SECONDS)

    async def is_cancel_requested(self, job_id: str) -> bool:
        return bool(await self.redis.exists(cancel_key(job_id)))

    async def touch_heartbeat(self, job_id: str) -> None:
        await self.redis.set(heartbeat_key(job_id), "1", ex=HEARTBEAT_TTL_SECONDS)

    async def heartbeat_alive(self, job_id: str) -> bool:
        return bool(await self.redis.exists(heartbeat_key(job_id)))
