from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings


def test_defaults_match_section_10_2(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("REDIS_URL", "STORAGE_DIR", "MAX_UPLOAD_MB", "CORS_ORIGINS", "JOB_TTL_MINUTES"):
        monkeypatch.delenv(name, raising=False)
    s = Settings()
    assert s.redis_url == "redis://redis:6379/0"
    assert s.storage_dir.as_posix() == "/app/storage"
    assert s.max_upload_mb == 100
    assert s.job_timeout_seconds == 120
    assert s.job_ttl_minutes == 60
    assert s.cleanup_interval_minutes == 5
    assert s.worker_max_jobs == 2
    assert s.worker_memory_limit_mb == 2048
    assert s.worker_ocr_memory_limit_mb == 4096
    assert s.max_queue_depth == 50
    assert s.min_free_disk_mb == 1024
    assert s.rate_limit_per_minute == 20
    assert s.cors_origins == ["http://localhost:5173"]


def test_derived_values() -> None:
    s = Settings(max_upload_mb=100, job_ttl_minutes=60, min_free_disk_mb=1024)
    assert s.max_upload_bytes == 100 * 1024 * 1024
    assert s.request_size_limit_bytes == 101 * 1024 * 1024
    assert s.redis_job_ttl_seconds == 65 * 60  # D5: JOB_TTL_MINUTES + 5
    assert s.min_free_disk_bytes == 1024 * 1024 * 1024


def test_env_overrides_and_cors_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_UPLOAD_MB", "7")
    monkeypatch.setenv("JOB_TTL_MINUTES", "10")
    monkeypatch.setenv("CORS_ORIGINS", "http://a.test, http://b.test ,")
    s = Settings()
    assert s.max_upload_mb == 7
    assert s.redis_job_ttl_seconds == 15 * 60
    assert s.cors_origins == ["http://a.test", "http://b.test"]


def test_invalid_env_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_UPLOAD_MB", "abc")
    with pytest.raises(ValidationError):
        Settings()
