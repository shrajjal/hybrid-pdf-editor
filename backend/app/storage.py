"""The only module that touches STORAGE_DIR.

Every path is built from a validated UUIDv4 plus constant file names, so user input never reaches
the filesystem. Writes go to a `.tmp` sibling first and are renamed into place.
"""

from __future__ import annotations

import gc
import json
import os
import shutil
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from app.errors import AppError
from app.schemas import ErrorCode

CHUNK_SIZE = 1024 * 1024  # 1 MiB
MAGIC_SCAN_BYTES = 1024
TRASH_RENAME_ATTEMPTS = 15
TRASH_RENAME_RETRY_DELAY_SECONDS = 0.05
RMTREE_RETRY_ATTEMPTS = 10
RMTREE_RETRY_DELAY_SECONDS = 0.05


def _rmtree_retry_onexc(func: Callable[..., Any], path: str, exc: BaseException) -> None:
    """`shutil.rmtree` onexc handler for Windows: a scanner or a just-closed native handle can hold
    a file for a moment (WinError 5/32). Retry the failed call; give up quietly on anything else."""
    if isinstance(exc, FileNotFoundError):
        return
    if not isinstance(exc, PermissionError):
        return  # best effort, same as ignore_errors=True; the cleanup cron retries later
    for _ in range(RMTREE_RETRY_ATTEMPTS):
        time.sleep(RMTREE_RETRY_DELAY_SECONDS)
        try:
            os.chmod(path, 0o700)  # clears a read-only attribute, if any
            func(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            continue
        except OSError:
            return


INPUT_PDF = "input.pdf"
INPUT_HTML = "input.html"
OPTIONS_JSON = "options.json"
META_JSON = "meta.json"
OUTPUT_PDF = "output.pdf"
ERROR_JSON = "error.json"  # written by a task child on a handled failure (design Section 15.3)
RESULT_JSON = "result.json"  # optional task child note, e.g. {"note": "no_gain"}
TASK_TMP_DIR = "tmp"  # the task child's TMPDIR, inside its job directory


class AsyncReadable(Protocol):
    async def read(self, size: int = -1) -> bytes: ...


def parse_job_id(raw: str) -> str:
    """Canonical lower-case UUIDv4 string, or `400 INVALID_JOB_ID`."""
    try:
        parsed = uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        raise AppError(ErrorCode.INVALID_JOB_ID, 400, "The job ID is not valid.") from None
    if parsed.version != 4 or str(parsed) != raw.lower():
        # Reject braces, URNs, and other alternate spellings: only the canonical form is accepted.
        raise AppError(ErrorCode.INVALID_JOB_ID, 400, "The job ID is not valid.")
    return str(parsed)


class Storage:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.jobs_root = self.root / "jobs"
        self.trash_root = self.root / "trash"

    def ensure_layout(self) -> None:
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.trash_root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ paths

    def job_dir(self, job_id: str) -> Path:
        canonical = parse_job_id(job_id)
        path = (self.jobs_root / canonical).resolve()
        if path.parent != self.jobs_root:
            raise AppError(ErrorCode.INVALID_JOB_ID, 400, "The job ID is not valid.")
        return path

    def job_dir_exists(self, job_id: str) -> bool:
        return self.job_dir(job_id).is_dir()

    def create_job_dir(self, job_id: str) -> Path:
        path = self.job_dir(job_id)
        path.mkdir(parents=False, exist_ok=False)
        return path

    def iter_job_ids(self) -> list[str]:
        """Canonical job IDs of every directory under jobs/. Other entries are ignored, never deleted."""
        try:
            entries = list(self.jobs_root.iterdir())
        except FileNotFoundError:
            return []
        ids: list[str] = []
        for entry in entries:
            if not entry.is_dir():
                continue
            try:
                job_id = parse_job_id(entry.name)
            except AppError:
                continue
            if job_id == entry.name:
                ids.append(job_id)
        return sorted(ids)

    def job_reference_time(self, job_id: str) -> datetime | None:
        """When the job was created: `meta.json` `created_at`, else the directory mtime (orphans).

        Returns None if the directory no longer exists.
        """
        meta = self.read_meta(job_id)
        raw = meta.get("created_at") if meta else None
        if isinstance(raw, str):
            parsed: datetime | None
            try:
                parsed = datetime.fromisoformat(raw)
            except ValueError:
                parsed = None
            if parsed is not None:
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        try:
            return datetime.fromtimestamp(self.job_dir(job_id).stat().st_mtime, UTC)
        except FileNotFoundError:
            return None

    # ------------------------------------------------------------ writes

    async def stream_upload(self, job_id: str, name: str, source: AsyncReadable, max_bytes: int) -> int:
        """Copy `source` to `<job_dir>/<name>` in 1 MiB chunks via a `.tmp` file. Returns the size."""
        final = self.job_dir(job_id) / name
        tmp = final.with_name(final.name + ".tmp")
        total = 0
        try:
            with tmp.open("wb") as out:  # noqa: ASYNC230 - local disk, 1 MiB chunks
                while chunk := await source.read(CHUNK_SIZE):
                    total += len(chunk)
                    if total > max_bytes:
                        raise AppError(
                            ErrorCode.FILE_TOO_LARGE, 413, "The upload exceeds the maximum allowed size."
                        )
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, final)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return total

    def atomic_write_bytes(self, path: Path, data: bytes) -> None:
        tmp = path.with_name(path.name + ".tmp")
        try:
            with tmp.open("wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def atomic_write_json(self, path: Path, obj: Any) -> None:
        self.atomic_write_bytes(path, json.dumps(obj, separators=(",", ":"), sort_keys=True).encode())

    def write_options(self, job_id: str, options: dict[str, Any]) -> None:
        self.atomic_write_json(self.job_dir(job_id) / OPTIONS_JSON, options)

    def write_meta(self, job_id: str, meta: dict[str, Any]) -> None:
        """meta.json holds timestamps, task type, and sizes only. Never content or file names."""
        self.atomic_write_json(self.job_dir(job_id) / META_JSON, meta)

    def read_meta(self, job_id: str) -> dict[str, Any] | None:
        try:
            data = json.loads((self.job_dir(job_id) / META_JSON).read_bytes())
        except (FileNotFoundError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    # ------------------------------------------------------------ reads and checks

    def output_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / OUTPUT_PDF

    def input_path(self, job_id: str, name: str) -> Path:
        return self.job_dir(job_id) / name

    @staticmethod
    def has_pdf_magic(path: Path) -> bool:
        with path.open("rb") as f:
            return b"%PDF-" in f.read(MAGIC_SCAN_BYTES)

    @staticmethod
    def is_utf8_text(path: Path) -> bool:
        try:
            with path.open("r", encoding="utf-8", errors="strict") as f:
                while f.read(CHUNK_SIZE):
                    pass
        except UnicodeDecodeError:
            return False
        return True

    def disk_free_bytes(self) -> int:
        return shutil.disk_usage(self.root).free

    def is_writable(self) -> bool:
        probe = self.root / f".readyz-{uuid.uuid4().hex}"
        try:
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError:
            return False
        return True

    # ------------------------------------------------------------ deletes

    def trash_and_delete(self, job_id: str) -> bool:
        """Rename the job directory into trash/, then remove it. Returns False if it did not exist.

        The rename makes a concurrent download see either the whole directory or nothing.
        """
        src = self.job_dir(job_id)
        dst = self.trash_root / f"{src.name}-{uuid.uuid4().hex[:8]}"
        self.trash_root.mkdir(parents=True, exist_ok=True)
        # A failed native call (e.g. pymupdf.open) can leave a file handle waiting for collection.
        gc.collect()
        for attempt in range(TRASH_RENAME_ATTEMPTS):
            try:
                os.replace(src, dst)
                break
            except FileNotFoundError:
                return False
            except PermissionError:
                # Windows: a virus scanner can briefly hold a file inside `src` open (WinError 5).
                if attempt == TRASH_RENAME_ATTEMPTS - 1:
                    # Fall back to deleting in place; loses the atomic-rename guarantee for this job only.
                    shutil.rmtree(src, onexc=_rmtree_retry_onexc)
                    return True
                time.sleep(TRASH_RENAME_RETRY_DELAY_SECONDS)
        shutil.rmtree(dst, onexc=_rmtree_retry_onexc)
        return True

    def purge_trash(self, min_age_seconds: float, now: datetime | None = None) -> int:
        """Remove leftovers in trash/ (from an rmtree that failed earlier) older than `min_age_seconds`.

        The age gate keeps this from racing a `trash_and_delete` that is still removing its entry.
        Returns the number of entries removed.
        """
        cutoff = (now or datetime.now(UTC)).timestamp() - min_age_seconds
        try:
            entries = list(self.trash_root.iterdir())
        except FileNotFoundError:
            return 0
        removed = 0
        for entry in entries:
            try:
                if entry.lstat().st_mtime > cutoff:
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, onexc=_rmtree_retry_onexc)
                else:
                    entry.unlink()
            except OSError:  # gone already, or held open on Windows: the next run retries
                continue
            if not entry.exists():
                removed += 1
        return removed
