"""Child-side half of the task contract (design Section 15.3).

Every entrypoint under `app/tasks/` runs as `python -m app.tasks.<name> <job_dir>` and ends with:

    if __name__ == "__main__":
        sys.exit(task_main(run))

`task_main` applies the resource limits passed by the supervisor, runs the task, and turns failures
into `error.json` plus exit code 1. Tracebacks and document content are never written.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from app.schemas import ErrorCode
from app.storage import ERROR_JSON, OUTPUT_PDF, RESULT_JSON

# Set by BasePdfService._child_env and read here, so limits apply inside the child (decision B:
# `preexec_fn` is unsafe when the parent has threads).
ENV_MEMORY_MB = "PDF_TASK_MEMORY_MB"
ENV_CPU_SECONDS = "PDF_TASK_CPU_SECONDS"

OUTPUT_TMP = OUTPUT_PDF + ".tmp"
OPEN_FILES_LIMIT = 256
CPU_HARD_LIMIT_EXTRA_SECONDS = 5
MAX_MESSAGE_CHARS = 300

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

GENERIC_FAILURE_MESSAGE = "The task failed unexpectedly."
OUT_OF_MEMORY_MESSAGE = "The document needs more memory than is available."


class TaskFailure(Exception):
    """A handled failure with a catalogue code and a message that is safe to show the user."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _env_int(name: str) -> int | None:
    raw = os.environ.get(name, "")
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def apply_rlimits_from_env() -> None:
    """Lower RLIMIT_AS, RLIMIT_CPU, RLIMIT_NOFILE, and RLIMIT_CORE for this process and its children.

    POSIX only. On Windows (local development) this is a no-op; the Docker image enforces the limits.
    """
    if sys.platform != "win32":
        import resource

        def lower(limit: int, soft: int, hard: int) -> None:
            # An unprivileged process may only lower its hard limit, so never ask for more than it has.
            _, current_hard = resource.getrlimit(limit)
            if current_hard != resource.RLIM_INFINITY:
                hard = min(hard, current_hard)
            resource.setrlimit(limit, (min(soft, hard), hard))

        memory_mb = _env_int(ENV_MEMORY_MB)
        if memory_mb:
            memory_bytes = memory_mb * 1024 * 1024
            lower(resource.RLIMIT_AS, memory_bytes, memory_bytes)
        cpu_seconds = _env_int(ENV_CPU_SECONDS)
        if cpu_seconds:
            lower(resource.RLIMIT_CPU, cpu_seconds, cpu_seconds + CPU_HARD_LIMIT_EXTRA_SECONDS)
        lower(resource.RLIMIT_NOFILE, OPEN_FILES_LIMIT, OPEN_FILES_LIMIT)
        lower(resource.RLIMIT_CORE, 0, 0)


ENCRYPTED_MESSAGE = (
    "Password-protected or encrypted PDFs are not supported. Remove the password and try again."
)
CORRUPT_MESSAGE = "The PDF could not be opened. It may be damaged."


def check_not_encrypted(doc: Any) -> None:
    """Child-side encrypted-input guard (design Section 15.3). Raises `TaskFailure`.

    Matches the gateway rule (`pdf_checks.check_pdf_openable`): owner-password-only files count too.
    """
    if doc.is_encrypted or doc.needs_pass or (doc.metadata or {}).get("encryption"):
        raise TaskFailure(ErrorCode.PDF_ENCRYPTED_UNSUPPORTED, ENCRYPTED_MESSAGE)


def open_input_pdf(path: Path) -> Any:
    """Open the job's input with PyMuPDF and reject encrypted, corrupt, or empty files.

    The bytes are read in Python so no OS handle stays open on `path` (Windows). The caller closes
    the returned document.
    """
    import pymupdf

    mu: Any = pymupdf
    try:
        doc = mu.open(stream=path.read_bytes(), filetype="pdf")
    except Exception:
        raise TaskFailure(ErrorCode.PDF_CORRUPT, CORRUPT_MESSAGE) from None
    try:
        check_not_encrypted(doc)
        if doc.page_count < 1:
            raise TaskFailure(ErrorCode.PDF_CORRUPT, CORRUPT_MESSAGE)
    except BaseException:
        doc.close()
        raise
    return doc


def _write_json_atomic(path: Path, obj: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def write_error(job_dir: Path, code: ErrorCode, message: str, detail: str | None = None) -> None:
    """`detail` carries an exception class name only; the supervisor logs it, never the user."""
    payload: dict[str, Any] = {"code": code.value, "message": message[:MAX_MESSAGE_CHARS]}
    if detail:
        payload["detail"] = detail
    _write_json_atomic(job_dir / ERROR_JSON, payload)


def write_result(job_dir: Path, note: str) -> None:
    _write_json_atomic(job_dir / RESULT_JSON, {"note": note})


def publish_output(job_dir: Path) -> None:
    """Rename `output.pdf.tmp` to `output.pdf`. Call only after every check has passed."""
    os.replace(job_dir / OUTPUT_TMP, job_dir / OUTPUT_PDF)


def discard_output(job_dir: Path) -> None:
    (job_dir / OUTPUT_TMP).unlink(missing_ok=True)


def task_main(run: Callable[[Path], None], argv: Sequence[str] | None = None) -> int:
    """Entrypoint wrapper. Returns the process exit code."""
    args = list(sys.argv if argv is None else argv)
    if len(args) != 2:
        return EXIT_USAGE
    job_dir = Path(args[1])
    apply_rlimits_from_env()
    try:
        run(job_dir)
    except TaskFailure as exc:
        discard_output(job_dir)
        write_error(job_dir, exc.code, exc.message)
        return EXIT_FAILED
    except MemoryError:
        discard_output(job_dir)
        write_error(job_dir, ErrorCode.OUT_OF_MEMORY, OUT_OF_MEMORY_MESSAGE)
        return EXIT_FAILED
    except Exception as exc:  # any unhandled failure becomes TASK_ERROR
        discard_output(job_dir)
        write_error(job_dir, ErrorCode.TASK_ERROR, GENERIC_FAILURE_MESSAGE, detail=type(exc).__name__)
        return EXIT_FAILED
    return EXIT_OK
