"""BasePdfService: real child processes (tests.child_tasks) for timeout, cancel, and result mapping.

These run on Windows and Linux. Tests that need POSIX signals are skipped on Windows and run in
Docker (M5/M12).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.schemas import ErrorCode
from app.services import base
from app.services.base import JobCancelled, ServiceError, _Outcome
from app.tasks._common import ENV_CPU_SECONDS, ENV_MEMORY_MB
from tests.child_tasks import HANDLED_MESSAGE, SECRET_TEXT
from tests.probe import BACKEND_ROOT, ProbeService, make_job_dir, wait_for_file

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals and rlimits")
KILL_TIMEOUT_SECONDS = 3  # long enough for a cold child start on Windows, short enough for CI


@pytest.fixture(autouse=True)
def child_pythonpath(monkeypatch: pytest.MonkeyPatch) -> None:
    """The child runs `python -m tests.child_tasks`, so it needs the backend root on its path."""
    monkeypatch.setenv("PYTHONPATH", str(BACKEND_ROOT))


class Recorder:
    def __init__(self) -> None:
        self.heartbeats = 0
        self.cancel_polls = 0

    async def heartbeat(self) -> None:
        self.heartbeats += 1

    async def never_cancelled(self) -> bool:
        self.cancel_polls += 1
        return False


def make_service(
    settings: Settings,
    *,
    timeout: int | None = None,
    is_cancelled: Callable[[], Awaitable[bool]] | None = None,
    recorder: Recorder | None = None,
) -> ProbeService:
    rec = recorder or Recorder()
    if timeout is not None:
        settings = settings.model_copy(update={"job_timeout_seconds": timeout})
    return ProbeService(settings, is_cancelled=is_cancelled or rec.never_cancelled, heartbeat=rec.heartbeat)


def _alive(pid: int) -> bool:
    psutil = pytest.importorskip("psutil")
    try:
        return bool(psutil.Process(pid).status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False


async def _gone(pid: int, max_wait_seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + max_wait_seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        await asyncio.sleep(0.05)
    return False


def _pid(job_dir: Path, name: str = "child.pid") -> int:
    return int((job_dir / name).read_text())


# ---------------------------------------------------------------- success and result mapping


async def test_success_returns_output_and_note(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "copy", "note": "no_gain"})
    result = await make_service(settings).run(job_dir)
    assert result.output_path == job_dir / "output.pdf"
    # make_pdf() embeds a random /ID, so compare with this job's own input, which "copy" duplicates.
    assert result.output_bytes == (job_dir / "input.pdf").stat().st_size
    assert result.note == "no_gain"
    assert not (job_dir / "output.pdf.tmp").exists()


async def test_handled_failure_maps_code_and_message(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "fail"})
    with pytest.raises(ServiceError) as info:
        await make_service(settings).run(job_dir)
    assert info.value.code is ErrorCode.PAGE_OUT_OF_RANGE
    assert info.value.message == HANDLED_MESSAGE


async def test_crash_is_task_error_without_exception_text(
    settings: Settings, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "crash"})
    with caplog.at_level(logging.WARNING, logger="app.services"), pytest.raises(ServiceError) as info:
        await make_service(settings).run(job_dir)
    assert info.value.code is ErrorCode.TASK_ERROR
    assert SECRET_TEXT not in info.value.message
    assert SECRET_TEXT not in (job_dir / "error.json").read_text()
    assert any(r.getMessage() == "task raised RuntimeError" for r in caplog.records)
    assert all(SECRET_TEXT not in r.getMessage() for r in caplog.records)


async def test_memory_error_is_out_of_memory(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "memory"})
    with pytest.raises(ServiceError) as info:
        await make_service(settings).run(job_dir)
    assert info.value.code is ErrorCode.OUT_OF_MEMORY


async def test_exit_zero_without_output_is_task_error(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "no_output"})
    with pytest.raises(ServiceError) as info:
        await make_service(settings).run(job_dir)
    assert info.value.code is ErrorCode.TASK_ERROR


async def test_invalid_output_is_rejected_and_removed(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "bad_output"})
    with pytest.raises(ServiceError) as info:
        await make_service(settings).run(job_dir)
    assert info.value.code is ErrorCode.TASK_ERROR
    assert not (job_dir / "output.pdf").exists()


async def test_unreadable_options_fail_before_spawn(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "copy", "unexpected": True})  # extra="forbid"
    with pytest.raises(ServiceError) as info:
        await make_service(settings).run(job_dir)
    assert info.value.code is ErrorCode.TASK_ERROR
    assert not (job_dir / "child.pid").exists()


async def test_child_environment_is_scrubbed(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REDIS_URL", "redis://:hunter2@redis:6379/0")
    monkeypatch.setenv("SOME_API_TOKEN", "secret")
    job_dir = make_job_dir(tmp_path, {"mode": "env"})
    await make_service(settings).run(job_dir)
    keys = {k.upper() for k in json.loads((job_dir / "env.json").read_text())}
    assert "REDIS_URL" not in keys and "SOME_API_TOKEN" not in keys
    assert {ENV_MEMORY_MB, ENV_CPU_SECONDS, "TMPDIR", "HOME"} <= keys
    assert (job_dir / "tmp").is_dir()


@posix_only
async def test_rlimits_applied_in_child(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "limits"})
    await make_service(settings).run(job_dir)
    limits = json.loads((job_dir / "limits.json").read_text())
    memory = settings.worker_memory_limit_mb * 1024 * 1024
    assert limits["RLIMIT_AS"] == [memory, memory]
    assert limits["RLIMIT_CPU"][0] == settings.job_timeout_seconds + base.CPU_LIMIT_MARGIN_SECONDS
    assert limits["RLIMIT_NOFILE"][1] <= 256
    assert limits["RLIMIT_CORE"] == [0, 0]


# ---------------------------------------------------------------- timeout


async def test_timeout_kills_child(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "sleep", "seconds": 60})
    started = time.monotonic()
    with pytest.raises(ServiceError) as info:
        await make_service(settings, timeout=KILL_TIMEOUT_SECONDS).run(job_dir)
    elapsed = time.monotonic() - started
    assert info.value.code is ErrorCode.TIMEOUT
    assert elapsed < KILL_TIMEOUT_SECONDS + ProbeService.kill_grace_seconds * 2 + 5
    assert await _gone(_pid(job_dir))


async def test_timeout_kills_grandchildren(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "grandchild", "seconds": 60})
    with pytest.raises(ServiceError) as info:
        await make_service(settings, timeout=KILL_TIMEOUT_SECONDS).run(job_dir)
    assert info.value.code is ErrorCode.TIMEOUT
    assert (job_dir / "grandchild.pid").exists(), "child started too slowly; raise KILL_TIMEOUT_SECONDS"
    assert await _gone(_pid(job_dir))
    assert await _gone(_pid(job_dir, "grandchild.pid"))


@posix_only
async def test_timeout_escalates_to_sigkill_when_sigterm_ignored(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "ignore_term", "seconds": 60})
    with pytest.raises(ServiceError) as info:
        await make_service(settings, timeout=KILL_TIMEOUT_SECONDS).run(job_dir)
    assert info.value.code is ErrorCode.TIMEOUT
    assert await _gone(_pid(job_dir))


@posix_only
async def test_sigkill_exit_is_out_of_memory(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "self_kill"})
    with pytest.raises(ServiceError) as info:
        await make_service(settings).run(job_dir)
    assert info.value.code is ErrorCode.OUT_OF_MEMORY


# ---------------------------------------------------------------- cancel and heartbeat


async def test_cancel_flag_kills_process_group(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "grandchild", "seconds": 60})

    async def cancelled_once_running() -> bool:
        return (job_dir / "grandchild.pid").exists()

    started = time.monotonic()
    with pytest.raises(JobCancelled):
        await make_service(settings, is_cancelled=cancelled_once_running).run(job_dir)
    assert time.monotonic() - started < 20  # far below the 120 s timeout
    assert await _gone(_pid(job_dir))
    assert await _gone(_pid(job_dir, "grandchild.pid"))


async def test_cancel_poll_errors_do_not_stop_polling(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "sleep", "seconds": 60})
    calls = 0

    async def flaky() -> bool:
        nonlocal calls
        calls += 1
        if calls <= 3:
            raise ConnectionError("redis unavailable")
        return True

    with pytest.raises(JobCancelled):
        await make_service(settings, is_cancelled=flaky).run(job_dir)
    assert calls >= 4


async def test_heartbeat_refreshed_at_spawn_and_periodically(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "copy", "seconds": 1.0})
    rec = Recorder()
    await make_service(settings, recorder=rec).run(job_dir)
    assert rec.heartbeats >= 3  # one at spawn, then every 0.2 s while the child runs
    assert rec.cancel_polls >= 5


async def test_heartbeat_errors_are_tolerated(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "copy", "seconds": 0.5})

    async def broken_heartbeat() -> None:
        raise ConnectionError("redis unavailable")

    rec = Recorder()
    service = ProbeService(settings, is_cancelled=rec.never_cancelled, heartbeat=broken_heartbeat)
    result = await service.run(job_dir)
    assert result.output_bytes > 0


async def test_outer_cancellation_kills_child_and_propagates(settings: Settings, tmp_path: Path) -> None:
    job_dir = make_job_dir(tmp_path, {"mode": "sleep", "seconds": 60})
    task = asyncio.create_task(make_service(settings).run(job_dir))
    assert await wait_for_file(job_dir / "child.pid")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _gone(_pid(job_dir))


# ---------------------------------------------------------------- kill sequence (no real process)


class FakeProc:
    def __init__(self) -> None:
        self.pid = 4242
        self.returncode: int | None = None
        self._exited = asyncio.Event()

    async def wait(self) -> int | None:
        await self._exited.wait()
        return self.returncode

    def exit(self, code: int) -> None:
        self.returncode = code
        self._exited.set()


@pytest.mark.parametrize("soft_works", [False, True])
async def test_kill_group_sends_term_then_kill(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, soft_works: bool
) -> None:
    proc = FakeProc()
    calls: list[tuple[int, bool]] = []

    async def fake_terminate(pid: int, *, force: bool) -> None:
        calls.append((pid, force))
        if force or soft_works:
            proc.exit(-9 if force else -15)

    monkeypatch.setattr(base, "terminate_process_tree", fake_terminate)
    started = time.monotonic()
    await make_service(settings)._kill_group(proc)  # type: ignore[arg-type]
    elapsed = time.monotonic() - started
    # SIGKILL always follows, so grandchildren die even when the leader honoured SIGTERM.
    assert calls == [(4242, False), (4242, True)]
    if soft_works:
        assert elapsed < ProbeService.kill_grace_seconds
    else:
        assert elapsed >= ProbeService.kill_grace_seconds * 0.9


# ---------------------------------------------------------------- _error_from_child units


def _write_error(job_dir: Path, payload: Any) -> None:
    (job_dir / "error.json").write_text(json.dumps(payload))


def test_error_json_unknown_code_is_task_error(settings: Settings, tmp_path: Path) -> None:
    _write_error(tmp_path, {"code": "NOT_A_CODE", "message": "x"})
    err = make_service(settings)._error_from_child(tmp_path, 1)
    assert err.code is ErrorCode.TASK_ERROR


def test_error_json_message_truncated(settings: Settings, tmp_path: Path) -> None:
    _write_error(tmp_path, {"code": "PDF_CORRUPT", "message": "m" * 1000})
    err = make_service(settings)._error_from_child(tmp_path, 1)
    assert err.code is ErrorCode.PDF_CORRUPT
    assert len(err.message) == base.MAX_ERROR_MESSAGE_CHARS


@pytest.mark.parametrize("payload", ["not json", ["a", "list"], {"code": "PDF_CORRUPT"}])
def test_malformed_error_json_falls_back(settings: Settings, tmp_path: Path, payload: Any) -> None:
    if isinstance(payload, str):
        (tmp_path / "error.json").write_text(payload)
    else:
        _write_error(tmp_path, payload)
    err = make_service(settings)._error_from_child(tmp_path, 1)
    assert err.code is ErrorCode.TASK_ERROR


def test_sigkill_returncode_without_error_json_is_oom(settings: Settings, tmp_path: Path) -> None:
    err = make_service(settings)._error_from_child(tmp_path, base._SIGKILL_RETURNCODE)
    assert err.code is ErrorCode.OUT_OF_MEMORY


@pytest.mark.parametrize(
    ("content", "expected"),
    [('{"note": "no_gain"}', "no_gain"), ('{"note": "<script>"}', None), ("{", None), ('{"note": 3}', None)],
)
def test_result_note_validation(
    settings: Settings, tmp_path: Path, content: str, expected: str | None
) -> None:
    (tmp_path / "result.json").write_text(content)
    assert make_service(settings).result_note(tmp_path) == expected


def test_finalize_outcomes_take_precedence(settings: Settings, tmp_path: Path) -> None:
    service = make_service(settings)
    with pytest.raises(JobCancelled):
        service._finalize(tmp_path, 0, _Outcome.CANCELLED)
    with pytest.raises(ServiceError) as info:
        service._finalize(tmp_path, 0, _Outcome.TIMED_OUT)
    assert info.value.code is ErrorCode.TIMEOUT
