"""Subprocess supervision for PDF tasks (design Sections 5.4 and 15.3).

A service runs its task as `python -m <entrypoint> <job_dir>` in a new process group, enforces the
wall-clock timeout, polls the Redis cancel flag, refreshes the heartbeat, and maps the child's exit
to a `ServiceResult` or a `ServiceError`.

Differences from the Section 15.3 sketch (approved in the M3 plan):
- Resource limits are applied by the child (`app.tasks._common`), not through `preexec_fn`.
- The watcher only reports a cancel request. The main path does the kill, so the 5 s grace period
  between SIGTERM and SIGKILL can't be cut short by cancelling the watcher.
- A Redis error while polling is logged and polling continues.
- The heartbeat is refreshed right after spawn as well as every 10 s.
- RLIMIT_CPU is the timeout plus a small margin. A SIGXCPU exit maps to TIMEOUT.
- Process groups: POSIX uses `start_new_session=True` and `os.killpg`. Windows (local development
  only) uses `CREATE_NEW_PROCESS_GROUP` and `taskkill /T`, then `taskkill /T /F`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar

from pydantic import ValidationError

from app.config import Settings
from app.schemas import ErrorCode, StrictModel, TaskType
from app.storage import ERROR_JSON, INPUT_PDF, OPTIONS_JSON, OUTPUT_PDF, RESULT_JSON, TASK_TMP_DIR
from app.tasks._common import ENV_CPU_SECONDS, ENV_MEMORY_MB

log = logging.getLogger("app.services")

KILL_GRACE_SECONDS = 5.0
HEARTBEAT_INTERVAL_SECONDS = 10.0
CANCEL_POLL_SECONDS = 1.0
CPU_LIMIT_MARGIN_SECONDS = 10
MAX_ERROR_MESSAGE_CHARS = 300

_DETAIL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,99}$")  # exception class names only
_NOTE_RE = re.compile(r"^[a-z_]{1,32}$")

_SIGKILL_RETURNCODE: int
_SIGXCPU_RETURNCODE: int | None
if sys.platform == "win32":
    _SIGKILL_RETURNCODE = -9  # never produced on Windows; kept so the mapping code is shared
    _SIGXCPU_RETURNCODE = None
else:
    _SIGKILL_RETURNCODE = -signal.SIGKILL
    _SIGXCPU_RETURNCODE = -signal.SIGXCPU


@dataclass(frozen=True, slots=True)
class ServiceResult:
    output_path: Path
    output_bytes: int
    note: str | None = None


class ServiceError(Exception):
    def __init__(self, code: ErrorCode, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, retryable


class JobCancelled(Exception):
    """The user cancelled the job and the process group was killed."""


class _Outcome(Enum):
    EXITED = "exited"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


# ---------------------------------------------------------------- process-group helpers


async def spawn_task_process(argv: list[str], cwd: Path, env: dict[str, str]) -> asyncio.subprocess.Process:
    """Start the child as the leader of a new process group (POSIX: pgid == pid)."""
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        **kwargs,
    )


async def terminate_process_tree(pid: int, *, force: bool) -> None:
    """Signal the child's whole process group (or, on Windows, its process tree). Never raises."""
    if sys.platform == "win32":
        taskkill = str(Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe")
        args = [taskkill, "/PID", str(pid), "/T", *(["/F"] if force else [])]
        with contextlib.suppress(OSError):
            killer = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------- base service


class BasePdfService:
    task_type: ClassVar[TaskType]
    options_model: ClassVar[type[StrictModel]]
    entrypoint: ClassVar[str]  # e.g. "app.tasks.ocr"
    input_filename: ClassVar[str] = INPUT_PDF

    # Class attributes so tests can shrink them in a subclass.
    kill_grace_seconds: ClassVar[float] = KILL_GRACE_SECONDS
    cancel_poll_seconds: ClassVar[float] = CANCEL_POLL_SECONDS
    heartbeat_interval_seconds: ClassVar[float] = HEARTBEAT_INTERVAL_SECONDS

    def __init__(
        self,
        settings: Settings,
        is_cancelled: Callable[[], Awaitable[bool]],
        heartbeat: Callable[[], Awaitable[None]],
    ) -> None:
        self._settings = settings
        self._is_cancelled = is_cancelled
        self._heartbeat = heartbeat

    # ------------------------------------------------------------ public API

    async def run(self, job_dir: Path) -> ServiceResult:
        """Template method. Raises ServiceError or JobCancelled; never returns a failed result."""
        try:
            options = self.options_model.model_validate_json((job_dir / OPTIONS_JSON).read_bytes())
        except (OSError, ValidationError):
            raise ServiceError(ErrorCode.TASK_ERROR, "The job's options could not be read.") from None
        await self.precheck(job_dir, options)
        returncode, outcome = await self._execute(job_dir)
        result = self._finalize(job_dir, returncode, outcome)
        try:
            await self.postcheck(job_dir, result)
        except BaseException:
            result.output_path.unlink(missing_ok=True)  # a rejected result must never stay servable
            raise
        return result

    # ------------------------------------------------------------ extension points

    def memory_limit_mb(self) -> int:
        """RLIMIT_AS for the child. OcrService overrides this with WORKER_OCR_MEMORY_LIMIT_MB."""
        return self._settings.worker_memory_limit_mb

    async def precheck(self, job_dir: Path, options: StrictModel) -> None:
        """Cheap validation before spawning a process (e.g. OCR language availability)."""

    async def postcheck(self, job_dir: Path, result: ServiceResult) -> None:
        """Validation of a finished `output.pdf` (e.g. RedactService's encryption check)."""

    def result_note(self, job_dir: Path) -> str | None:
        """The optional `note` from the child's `result.json` (e.g. "no_gain")."""
        data = _read_json_object(job_dir / RESULT_JSON)
        note = data.get("note") if data else None
        return note if isinstance(note, str) and _NOTE_RE.match(note) else None

    # ------------------------------------------------------------ subprocess supervision

    def _child_env(self, job_dir: Path) -> dict[str, str]:
        """Scrubbed environment: no REDIS_URL or other secrets."""
        tmp = str(job_dir / TASK_TMP_DIR)
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(job_dir),
            "TMPDIR": tmp,
            "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "OMP_THREAD_LIMIT": "1",
            ENV_MEMORY_MB: str(self.memory_limit_mb()),
            ENV_CPU_SECONDS: str(self._settings.job_timeout_seconds + CPU_LIMIT_MARGIN_SECONDS),
        }
        for name in ("PYTHONPATH", "TESSDATA_PREFIX"):
            value = os.environ.get(name)
            if value:
                env[name] = value
        if sys.platform == "win32":
            # The interpreter can't start without SYSTEMROOT. TEMP and TMP are the Windows TMPDIR.
            env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")
            env["TEMP"] = env["TMP"] = tmp
        return env

    async def _execute(self, job_dir: Path) -> tuple[int, _Outcome]:
        (job_dir / TASK_TMP_DIR).mkdir(exist_ok=True)
        argv = [sys.executable, "-m", self.entrypoint, str(job_dir)]
        proc = await spawn_task_process(argv, job_dir, self._child_env(job_dir))

        cancel_requested = asyncio.Event()
        waiter = asyncio.create_task(proc.wait())
        watcher = asyncio.create_task(self._watch(cancel_requested))
        tasks: set[asyncio.Future[Any]] = {waiter, watcher}
        outcome = _Outcome.EXITED
        try:
            await self._safe_heartbeat()
            done, _ = await asyncio.wait(
                tasks,
                timeout=self._settings.job_timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_requested.is_set():
                outcome = _Outcome.CANCELLED
            elif waiter not in done:
                outcome = _Outcome.TIMED_OUT
            if waiter not in done:
                await self._kill_group(proc)
        except asyncio.CancelledError:  # ARQ abort, ARQ job_timeout backstop, or worker shutdown
            await asyncio.shield(self._kill_group(proc))
            raise
        finally:
            watcher.cancel()
            waiter.cancel()
            await asyncio.gather(watcher, waiter, return_exceptions=True)
            if sys.platform != "win32" and proc.returncode is not None:
                # The leader is gone; SIGKILL anything it left behind in its group (e.g. Ghostscript).
                await terminate_process_tree(proc.pid, force=True)

        returncode = proc.returncode if proc.returncode is not None else _SIGKILL_RETURNCODE
        return returncode, outcome

    async def _watch(self, cancel_requested: asyncio.Event) -> None:
        """Polls the cancel flag every second and refreshes the heartbeat every 10 s.

        Returns only when a cancel is requested; otherwise `_execute` cancels it.
        """
        loop = asyncio.get_running_loop()
        next_heartbeat = loop.time() + self.heartbeat_interval_seconds
        while True:
            await asyncio.sleep(self.cancel_poll_seconds)
            try:
                if await self._is_cancelled():
                    cancel_requested.set()
                    return
            except Exception:
                log.warning("cancel poll failed; will retry", exc_info=True)
            if loop.time() >= next_heartbeat:
                next_heartbeat = loop.time() + self.heartbeat_interval_seconds
                await self._safe_heartbeat()

    async def _safe_heartbeat(self) -> None:
        try:
            await self._heartbeat()
        except Exception:
            log.warning("heartbeat refresh failed; will retry", exc_info=True)

    async def _kill_group(self, proc: asyncio.subprocess.Process) -> None:
        """SIGTERM the group, wait up to the grace period, then SIGKILL the group.

        SIGKILL is sent even if the leader exited during the grace period, so its children are reaped.
        """
        if proc.returncode is None:
            await terminate_process_tree(proc.pid, force=False)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=self.kill_grace_seconds)
        await terminate_process_tree(proc.pid, force=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=self.kill_grace_seconds)
        if proc.returncode is None:
            log.error("task process did not exit after SIGKILL", extra={"task_type": self.task_type.value})

    # ------------------------------------------------------------ result mapping

    def _finalize(self, job_dir: Path, returncode: int, outcome: _Outcome) -> ServiceResult:
        if outcome is _Outcome.CANCELLED:
            raise JobCancelled
        if outcome is _Outcome.TIMED_OUT:
            raise ServiceError(
                ErrorCode.TIMEOUT, f"Processing exceeded {self._settings.job_timeout_seconds} seconds."
            )
        if returncode != 0:
            raise self._error_from_child(job_dir, returncode)
        output = job_dir / OUTPUT_PDF
        if not output.is_file():
            raise ServiceError(ErrorCode.TASK_ERROR, "The task finished without producing a result.")
        with output.open("rb") as fh:
            valid = fh.read(5) == b"%PDF-"
        if not valid:
            output.unlink(missing_ok=True)  # never leave a servable invalid file behind
            raise ServiceError(ErrorCode.TASK_ERROR, "The task produced an invalid PDF.")
        return ServiceResult(output, output.stat().st_size, self.result_note(job_dir))

    def _error_from_child(self, job_dir: Path, returncode: int) -> ServiceError:
        data = _read_json_object(job_dir / ERROR_JSON)
        if data is not None:
            detail = data.get("detail")
            if isinstance(detail, str) and _DETAIL_RE.match(detail):
                log.warning(
                    "task raised %s",
                    detail,
                    extra={"job_id": job_dir.name, "task_type": self.task_type.value},
                )
            message = data.get("message")
            raw_code = data.get("code")
            code: ErrorCode | None = None
            if isinstance(raw_code, str):
                try:
                    code = ErrorCode(raw_code)
                except ValueError:
                    code = None
            if code is not None and isinstance(message, str) and message.strip():
                return ServiceError(code, message.strip()[:MAX_ERROR_MESSAGE_CHARS])
        if returncode == _SIGKILL_RETURNCODE:  # kernel or cgroup OOM killer
            return ServiceError(ErrorCode.OUT_OF_MEMORY, "The document needs more memory than is available.")
        if _SIGXCPU_RETURNCODE is not None and returncode == _SIGXCPU_RETURNCODE:
            return ServiceError(
                ErrorCode.TIMEOUT, f"Processing exceeded {self._settings.job_timeout_seconds} seconds."
            )
        return ServiceError(ErrorCode.TASK_ERROR, "The task failed unexpectedly.")
