"""Runtime configuration (design Section 10.2). Every value comes from an environment variable."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MIB = 1024 * 1024


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore", frozen=True)

    redis_url: str = "redis://redis:6379/0"
    storage_dir: Path = Path("/app/storage")
    max_upload_mb: int = Field(default=100, ge=1)
    job_timeout_seconds: int = Field(default=120, ge=1)
    job_ttl_minutes: int = Field(default=60, ge=1)
    cleanup_interval_minutes: int = Field(default=5, ge=1)
    worker_max_jobs: int = Field(default=2, ge=1)
    worker_memory_limit_mb: int = Field(default=2048, ge=64)
    worker_ocr_memory_limit_mb: int = Field(default=4096, ge=64)
    max_queue_depth: int = Field(default=50, ge=1)
    min_free_disk_mb: int = Field(default=1024, ge=0)
    rate_limit_per_minute: int = Field(default=20, ge=1)
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["http://localhost:5173"])

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        # CORS_ORIGINS is a comma-separated list, e.g. "http://localhost:5173,http://127.0.0.1:5173".
        if isinstance(value, str):
            return [o.strip() for o in value.split(",") if o.strip()]
        return value

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * MIB

    @property
    def request_size_limit_bytes(self) -> int:
        """Whole-request cap: the upload plus 1 MiB for multipart framing and the options field."""
        return self.max_upload_bytes + MIB

    @property
    def min_free_disk_bytes(self) -> int:
        return self.min_free_disk_mb * MIB

    @property
    def redis_job_ttl_seconds(self) -> int:
        """Redis `job:{id}` TTL: artifact lifetime plus 5 minutes (design decision D5)."""
        return (self.job_ttl_minutes + 5) * 60


@lru_cache
def get_settings() -> Settings:
    return Settings()
