from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI, Request

from app.config import Settings


def _add_echo_route(app: FastAPI) -> list[int]:
    calls: list[int] = []

    @app.post("/api/v1/_test/echo-size")
    async def echo(request: Request) -> dict[str, int]:
        body = await request.body()
        calls.append(len(body))
        return {"size": len(body)}

    return calls


async def test_request_id_generated_and_echoed(client: httpx.AsyncClient) -> None:
    r = await client.get("/healthz")
    generated = r.headers["X-Request-ID"]
    assert len(generated) == 32

    r = await client.get("/healthz", headers={"X-Request-ID": "abc-DEF_123.456"})
    assert r.headers["X-Request-ID"] == "abc-DEF_123.456"


@pytest.mark.parametrize("bad", ["short", "has space in it", "x" * 200, "inject\r\nx"])
async def test_unsafe_request_id_replaced(client: httpx.AsyncClient, bad: str) -> None:
    try:
        r = await client.get("/healthz", headers={"X-Request-ID": bad})
    except (httpx.LocalProtocolError, ValueError):
        return  # httpx itself refuses CR/LF headers, which is also fine
    assert r.headers["X-Request-ID"] != bad


async def test_declared_length_over_limit_is_413_before_handler(
    app: FastAPI, client: httpx.AsyncClient, settings: Settings
) -> None:
    calls = _add_echo_route(app)
    body = b"x" * (settings.request_size_limit_bytes + 1)
    r = await client.post("/api/v1/_test/echo-size", content=body)
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "FILE_TOO_LARGE"
    assert r.json()["error"]["request_id"] == r.headers["X-Request-ID"]
    assert calls == []


async def test_chunked_body_over_limit_is_413(
    app: FastAPI, client: httpx.AsyncClient, settings: Settings
) -> None:
    calls = _add_echo_route(app)
    limit = settings.request_size_limit_bytes

    async def chunks() -> AsyncIterator[bytes]:
        sent = 0
        while sent <= limit:
            yield b"x" * 65536
            sent += 65536

    r = await client.post("/api/v1/_test/echo-size", content=chunks())
    assert "content-length" not in {k.lower() for k in r.request.headers}
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "FILE_TOO_LARGE"
    assert calls == []


async def test_body_under_limit_passes(app: FastAPI, client: httpx.AsyncClient) -> None:
    _add_echo_route(app)
    r = await client.post("/api/v1/_test/echo-size", content=b"x" * 1000)
    assert r.status_code == 200
    assert r.json() == {"size": 1000}


async def test_no_store_only_on_job_routes(client: httpx.AsyncClient) -> None:
    r = await client.get(f"/api/v1/jobs/{uuid.uuid4()}")  # 404, but still a job route
    assert r.headers["Cache-Control"] == "no-store"
    r = await client.post("/api/v1/_test/echo-size", content=b"x")  # unregistered here: 404, no header
    assert "Cache-Control" not in r.headers
    r = await client.get("/healthz")
    assert "Cache-Control" not in r.headers


async def test_cors_allows_configured_origin(client: httpx.AsyncClient) -> None:
    r = await client.get("/healthz", headers={"Origin": "http://localhost:5173"})
    assert r.headers["access-control-allow-origin"] == "http://localhost:5173"
    r = await client.get("/healthz", headers={"Origin": "http://evil.test"})
    assert "access-control-allow-origin" not in r.headers


async def test_access_log_is_structured_and_minimal(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    from app.logging_config import JsonFormatter

    with caplog.at_level(logging.INFO, logger="app.access"):
        await client.get("/healthz?name=secret-document.pdf", headers={"X-Request-ID": "trace-abcdef12"})
    record = next(r for r in caplog.records if r.name == "app.access")
    line = JsonFormatter().format(record)
    assert '"request_id": "trace-abcdef12"' in line
    assert '"path": "/healthz"' in line
    assert "secret-document" not in line
