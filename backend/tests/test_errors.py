from __future__ import annotations

import httpx
from fastapi import FastAPI
from pydantic import BaseModel

from app.errors import AppError
from app.schemas import ErrorCode


class Body(BaseModel):
    count: int


def _add_routes(app: FastAPI) -> None:
    @app.get("/boom/app-error")
    async def app_error() -> None:
        raise AppError(ErrorCode.QUEUE_FULL, 503, "Busy.", headers={"Retry-After": "5"})

    @app.post("/boom/validation")
    async def validation(body: Body) -> dict[str, int]:
        return {"count": body.count}

    @app.get("/boom/unhandled")
    async def unhandled() -> None:
        raise RuntimeError("secret /app/storage/jobs/abc path and document text")


async def test_app_error_envelope(app: FastAPI, client: httpx.AsyncClient) -> None:
    _add_routes(app)
    r = await client.get("/boom/app-error", headers={"X-Request-ID": "req-12345678"})
    assert r.status_code == 503
    assert r.headers["Retry-After"] == "5"
    assert r.headers["X-Request-ID"] == "req-12345678"
    err = r.json()["error"]
    assert err == {"code": "QUEUE_FULL", "message": "Busy.", "retryable": True, "request_id": "req-12345678"}


async def test_validation_maps_to_invalid_options(app: FastAPI, client: httpx.AsyncClient) -> None:
    _add_routes(app)
    r = await client.post("/boom/validation", json={"count": "not-a-number"})
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "INVALID_OPTIONS"
    assert err["retryable"] is False
    assert err["request_id"]
    assert err["details"][0]["loc"] == ["body", "count"]


async def test_unhandled_is_generic_500(app: FastAPI, client: httpx.AsyncClient) -> None:
    _add_routes(app)
    r = await client.get("/boom/unhandled")
    assert r.status_code == 500
    err = r.json()["error"]
    assert err["code"] == "INTERNAL_ERROR"
    assert err["message"] == "Internal server error."
    assert "secret" not in r.text and "/app/storage" not in r.text
    assert r.headers.get("X-Request-ID") == err["request_id"]


async def test_unknown_route_uses_envelope(client: httpx.AsyncClient) -> None:
    r = await client.get("/no/such/route")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "JOB_NOT_FOUND"
