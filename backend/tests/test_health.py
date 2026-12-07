from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from app.storage import Storage


async def test_healthz(client: httpx.AsyncClient) -> None:
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


async def test_readyz_ok(client: httpx.AsyncClient) -> None:
    r = await client.get("/readyz")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ready",
        "checks": {"redis": True, "storage_writable": True, "disk_free": True},
    }


async def test_readyz_redis_down(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken_ping() -> bool:
        raise ConnectionError("down")

    monkeypatch.setattr(app.state.redis, "ping", broken_ping)
    r = await client.get("/readyz")
    assert r.status_code == 503
    err = r.json()["error"]
    assert err["code"] == "INTERNAL_ERROR"
    assert err["retryable"] is True
    assert err["details"] == [{"loc": ["redis"], "msg": "check failed"}]


async def test_readyz_storage_not_writable(
    storage: Storage, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage, "is_writable", lambda: False)
    r = await client.get("/readyz")
    assert r.status_code == 503
    assert r.json()["error"]["details"] == [{"loc": ["storage_writable"], "msg": "check failed"}]


async def test_readyz_below_threshold(
    app: FastAPI, storage: Storage, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.state.settings = app.state.settings.model_copy(update={"min_free_disk_mb": 1024})
    monkeypatch.setattr(storage, "disk_free_bytes", lambda: 10 * 1024 * 1024)
    r = await client.get("/readyz")
    assert r.status_code == 503
    assert r.json()["error"]["details"] == [{"loc": ["disk_free"], "msg": "check failed"}]
