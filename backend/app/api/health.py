"""Liveness and readiness probes (design Section 6.5)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.api.deps import RedisDep, SettingsDep, StorageDep
from app.errors import error_response
from app.schemas import ErrorCode, ErrorDetail

router = APIRouter()


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz", response_model=None)
async def readyz(
    request: Request, settings: SettingsDep, redis: RedisDep, storage: StorageDep
) -> dict[str, Any] | JSONResponse:
    try:
        redis_ok = bool(await redis.ping())
    except Exception:
        redis_ok = False
    storage_ok = storage.is_writable()
    try:
        disk_ok = storage.disk_free_bytes() >= settings.min_free_disk_bytes
    except OSError:
        disk_ok = False

    checks = {"redis": redis_ok, "storage_writable": storage_ok, "disk_free": disk_ok}
    if all(checks.values()):
        return {"status": "ready", "checks": checks}
    failed = [ErrorDetail(loc=[name], msg="check failed") for name, ok in checks.items() if not ok]
    return error_response(
        request, 503, ErrorCode.INTERNAL_ERROR, "Service not ready.", retryable=True, details=failed
    )
