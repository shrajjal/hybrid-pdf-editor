from __future__ import annotations

import json
import uuid

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis

from app.config import Settings
from app.jobs_store import JobsStore
from app.storage import Storage
from tests.conftest import FakeQueue
from tests.pdfs import make_corrupt_pdf, make_encrypted_pdf, make_pdf


async def submit(
    client: httpx.AsyncClient,
    task: str = "compress",
    data: bytes | None = None,
    options: object = None,
    filename: str = "doc.pdf",
    content_type: str = "application/pdf",
) -> httpx.Response:
    form = {"options": options if isinstance(options, str) else json.dumps(options or {})}
    files = {"file": (filename, make_pdf() if data is None else data, content_type)}
    return await client.post(f"/api/v1/jobs/{task}", data=form, files=files)


def _job_dirs(storage: Storage) -> list[str]:
    return sorted(p.name for p in storage.jobs_root.iterdir())


def _assert_error(r: httpx.Response, status: int, code: str) -> dict[str, object]:
    assert r.status_code == status, r.text
    err: dict[str, object] = r.json()["error"]
    assert err["code"] == code
    assert err["request_id"] == r.headers["X-Request-ID"]
    return err


async def test_submit_happy_path(
    client: httpx.AsyncClient, storage: Storage, jobs_store: JobsStore, fake_queue: FakeQueue, redis: Redis
) -> None:
    pdf = make_pdf(pages=2)
    r = await submit(client, "compress", pdf, {"preset": "high"}, filename="Secret Name.pdf")
    assert r.status_code == 202, r.text
    body = r.json()
    job_id = body["job_id"]
    assert body["status"] == "queued"
    assert uuid.UUID(job_id).version == 4
    assert r.headers["Location"] == f"/api/v1/jobs/{job_id}"
    assert r.headers["Retry-After"] == "1"
    assert r.headers["Cache-Control"] == "no-store"

    d = storage.job_dir(job_id)
    assert sorted(p.name for p in d.iterdir()) == ["input.pdf", "meta.json", "options.json"]
    assert (d / "input.pdf").read_bytes() == pdf
    assert json.loads((d / "options.json").read_text()) == {
        "preset": "high",
        "target_dpi": None,
        "jpeg_quality": None,
    }
    meta = json.loads((d / "meta.json").read_text())
    assert meta["task_type"] == "compress" and meta["input_bytes"] == len(pdf)
    assert "Secret" not in (d / "meta.json").read_text()  # user file names never reach disk

    job = await jobs_store.get(job_id)
    assert job is not None and job["status"] == "queued" and job["task_type"] == "compress"
    assert 60 * 60 < await redis.ttl(f"job:{job_id}") <= 65 * 60
    assert fake_queue.enqueued == [(job_id, "compress")]


async def test_html_job_stores_input_html(client: httpx.AsyncClient, storage: Storage) -> None:
    html = "<html><body><p>héllo</p></body></html>".encode()
    r = await submit(client, "html-to-pdf", html, {"page_size": "Letter"}, "a.html", "text/html")
    assert r.status_code == 202, r.text
    d = storage.job_dir(r.json()["job_id"])
    assert (d / "input.html").read_bytes() == html
    assert not (d / "input.pdf").exists()


async def test_html_must_be_utf8(client: httpx.AsyncClient, storage: Storage) -> None:
    r = await submit(client, "html-to-pdf", b"<p>\xff\xfe</p>", {}, "a.html", "text/html")
    _assert_error(r, 415, "INVALID_FILE_TYPE")
    assert _job_dirs(storage) == []


async def test_unknown_task_type(client: httpx.AsyncClient, storage: Storage) -> None:
    r = await submit(client, "translate")
    _assert_error(r, 404, "UNKNOWN_TASK_TYPE")
    assert _job_dirs(storage) == []


@pytest.mark.parametrize(
    ("task", "options", "loc"),
    [
        ("compress", "{not json", ["options"]),
        ("compress", "[1, 2]", ["options"]),
        ("compress", {"preset": "ultra"}, ["options", "preset"]),
        ("compress", {"unknown_field": 1}, ["options", "unknown_field"]),
        ("ocr", {"languages": ["../etc"]}, ["options", "languages", 0]),
        ("redact", {"regions": []}, ["options", "regions"]),
        (
            "redact",
            {"regions": [{"page": 0, "x": 1, "y": 1, "w": 0, "h": 5}]},
            ["options", "regions", 0, "w"],
        ),
    ],
)
async def test_invalid_options(
    client: httpx.AsyncClient, storage: Storage, task: str, options: object, loc: list[object]
) -> None:
    r = await submit(client, task, options=options)
    err = _assert_error(r, 422, "INVALID_OPTIONS")
    details = err["details"]
    assert isinstance(details, list)
    assert details[0]["loc"] == loc
    assert _job_dirs(storage) == []


async def test_redact_non_finite_rejected(client: httpx.AsyncClient) -> None:
    raw = '{"regions": [{"page": 0, "x": NaN, "y": 1, "w": 5, "h": 5}]}'
    r = await submit(client, "redact", options=raw)
    _assert_error(r, 422, "INVALID_OPTIONS")


async def test_not_a_pdf(client: httpx.AsyncClient, storage: Storage) -> None:
    r = await submit(client, data=b"\x89PNG\r\n\x1a\n" + b"0" * 100, content_type="image/png")
    _assert_error(r, 415, "INVALID_FILE_TYPE")
    assert _job_dirs(storage) == []


@pytest.mark.parametrize("user_pw", ["user", ""])
async def test_encrypted_pdf_rejected_and_cleaned_up(
    client: httpx.AsyncClient, storage: Storage, fake_queue: FakeQueue, redis: Redis, user_pw: str
) -> None:
    r = await submit(client, "ocr", make_encrypted_pdf(user_pw=user_pw))
    err = _assert_error(r, 422, "PDF_ENCRYPTED_UNSUPPORTED")
    assert err["retryable"] is False
    assert _job_dirs(storage) == []
    assert list(storage.trash_root.iterdir()) == []
    assert fake_queue.enqueued == []
    assert [k async for k in redis.scan_iter("job:*")] == []


async def test_corrupt_pdf_rejected(client: httpx.AsyncClient, storage: Storage) -> None:
    r = await submit(client, "ocr", make_corrupt_pdf())
    _assert_error(r, 422, "PDF_CORRUPT")
    assert _job_dirs(storage) == []


async def test_upload_over_cap_rejected(
    client: httpx.AsyncClient, settings: Settings, storage: Storage
) -> None:
    # Within the request limit (upload + 1 MiB) but over MAX_UPLOAD_MB: caught by the streaming copy.
    data = b"%PDF-1.7\n" + b"0" * settings.max_upload_bytes
    r = await submit(client, data=data)
    _assert_error(r, 413, "FILE_TOO_LARGE")
    assert _job_dirs(storage) == []


async def test_request_over_limit_rejected_by_middleware(
    client: httpx.AsyncClient, settings: Settings
) -> None:
    data = b"%PDF-1.7\n" + b"0" * (settings.request_size_limit_bytes + 10)
    r = await submit(client, data=data)
    _assert_error(r, 413, "FILE_TOO_LARGE")


async def test_queue_full(client: httpx.AsyncClient, fake_queue: FakeQueue, storage: Storage) -> None:
    fake_queue.fixed_depth = 50
    r = await submit(client)
    err = _assert_error(r, 503, "QUEUE_FULL")
    assert err["retryable"] is True
    assert r.headers["Retry-After"] == "5"
    assert _job_dirs(storage) == []


async def test_storage_full(
    app: FastAPI, client: httpx.AsyncClient, storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.state.settings = app.state.settings.model_copy(update={"min_free_disk_mb": 1024})
    monkeypatch.setattr(storage, "disk_free_bytes", lambda: 100 * 1024 * 1024)
    r = await submit(client)
    err = _assert_error(r, 503, "QUEUE_FULL")
    assert "storage full" in str(err["message"]).lower()
    assert "Retry-After" in r.headers
    assert _job_dirs(storage) == []


async def test_rate_limit(app: FastAPI, client: httpx.AsyncClient) -> None:
    app.state.settings = app.state.settings.model_copy(update={"rate_limit_per_minute": 2})
    assert (await submit(client)).status_code == 202
    assert (await submit(client)).status_code == 202
    r = await submit(client)
    err = _assert_error(r, 429, "RATE_LIMITED")
    assert err["retryable"] is True
    assert 1 <= int(r.headers["Retry-After"]) <= 60


async def test_rate_limit_ignores_forwarded_for(app: FastAPI, client: httpx.AsyncClient) -> None:
    app.state.settings = app.state.settings.model_copy(update={"rate_limit_per_minute": 1})
    assert (await submit(client)).status_code == 202
    form = {"options": "{}"}
    files = {"file": ("a.pdf", make_pdf(), "application/pdf")}
    r = await client.post(
        "/api/v1/jobs/compress", data=form, files=files, headers={"X-Forwarded-For": "203.0.113.9"}
    )
    _assert_error(r, 429, "RATE_LIMITED")


async def test_enqueue_failure_rolls_back(
    client: httpx.AsyncClient, fake_queue: FakeQueue, storage: Storage, redis: Redis
) -> None:
    fake_queue.fail_enqueue = True
    r = await submit(client)
    err = _assert_error(r, 503, "ENQUEUE_FAILED")
    assert err["retryable"] is True
    assert _job_dirs(storage) == []
    assert [k async for k in redis.scan_iter("job:*")] == []


async def test_missing_file_part(client: httpx.AsyncClient) -> None:
    r = await client.post("/api/v1/jobs/compress", data={"options": "{}"})
    _assert_error(r, 422, "INVALID_OPTIONS")


async def test_options_default_to_empty_object(client: httpx.AsyncClient, storage: Storage) -> None:
    files = {"file": ("a.pdf", make_pdf(), "application/pdf")}
    r = await client.post("/api/v1/jobs/ocr", files=files)
    assert r.status_code == 202, r.text
    opts = json.loads((storage.job_dir(r.json()["job_id"]) / "options.json").read_text())
    assert opts["languages"] == ["eng"] and opts["mode"] == "skip_text"
