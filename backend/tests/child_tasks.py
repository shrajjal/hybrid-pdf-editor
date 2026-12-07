"""Test-only task child: `python -m tests.child_tasks <job_dir>`.

The `mode` option picks a behaviour, so the supervisor can be tested with real processes and no
OCR, compression, or WeasyPrint dependencies. Uses the same `task_main` wrapper as the real tasks.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from app.schemas import ErrorCode
from app.tasks._common import OUTPUT_TMP, TaskFailure, publish_output, task_main, write_result

HANDLED_MESSAGE = "A region refers to a page that does not exist."
SECRET_TEXT = "secret document text"


def _sleep(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        time.sleep(0.05)


def _copy_input(job_dir: Path, note: str | None) -> None:
    shutil.copyfile(job_dir / "input.pdf", job_dir / OUTPUT_TMP)
    if note:
        write_result(job_dir, note)
    publish_output(job_dir)


def run(job_dir: Path) -> None:
    options = json.loads((job_dir / "options.json").read_text(encoding="utf-8"))
    mode: str = options["mode"]
    seconds = float(options.get("seconds", 0))
    (job_dir / "child.pid").write_text(str(os.getpid()))

    if mode == "copy":
        _sleep(seconds)
        _copy_input(job_dir, options.get("note"))
    elif mode == "env":
        (job_dir / "env.json").write_text(json.dumps(sorted(os.environ)))
        _copy_input(job_dir, None)
    elif mode == "sleep":
        _sleep(seconds)
    elif mode == "ignore_term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        (job_dir / "ready").write_text("1")
        _sleep(seconds)
    elif mode == "grandchild":
        grandchild = subprocess.Popen(  # same process group / tree as this child
            [sys.executable, "-c", "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        (job_dir / "grandchild.pid").write_text(str(grandchild.pid))
        _sleep(seconds)
    elif mode == "fail":
        raise TaskFailure(ErrorCode.PAGE_OUT_OF_RANGE, HANDLED_MESSAGE)
    elif mode == "crash":
        raise RuntimeError(SECRET_TEXT)
    elif mode == "memory":
        raise MemoryError
    elif mode == "no_output":
        return
    elif mode == "bad_output":
        (job_dir / "output.pdf").write_bytes(b"not a pdf at all")
    elif mode == "self_kill":
        os.kill(os.getpid(), signal.SIGKILL)  # POSIX only; mimics the OOM killer
    elif mode == "limits":  # POSIX only
        import resource

        limits = {
            name: list(resource.getrlimit(getattr(resource, name)))
            for name in ("RLIMIT_AS", "RLIMIT_CPU", "RLIMIT_NOFILE", "RLIMIT_CORE")
        }
        (job_dir / "limits.json").write_text(json.dumps(limits))
        _copy_input(job_dir, None)
    else:
        raise ValueError("unknown mode")


if __name__ == "__main__":
    sys.exit(task_main(run))
