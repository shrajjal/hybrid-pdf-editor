"""Redaction service (design Section 15.3). The work runs in `app.tasks.redact`.

`postcheck` re-opens the finished `output.pdf` in the worker and rejects it if it carries an
`/Encrypt` dictionary. The child saves with encryption off, so this is a defence-in-depth check.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, ClassVar

from app.schemas import ErrorCode, RedactOptions, StrictModel, TaskType
from app.services.base import BasePdfService, ServiceError, ServiceResult

ENCRYPTED_OUTPUT_MESSAGE = "The redacted file failed a final check. No result was produced."


def output_is_encrypted(path: Path) -> bool:
    """True if the PDF is encrypted, needs a password, or has `/Encrypt` in its trailer.

    Unreadable output counts as failing the check.
    """
    import pymupdf

    mu: Any = pymupdf
    try:
        doc = mu.open(stream=path.read_bytes(), filetype="pdf")
    except Exception:
        return True
    try:
        if doc.is_encrypted or doc.needs_pass or (doc.metadata or {}).get("encryption"):
            return True
        kind, _ = doc.xref_get_key(-1, "Encrypt")  # -1 is the trailer
        return bool(kind != "null")
    finally:
        doc.close()


class RedactService(BasePdfService):
    task_type: ClassVar[TaskType] = TaskType.REDACT
    options_model: ClassVar[type[StrictModel]] = RedactOptions
    entrypoint: ClassVar[str] = "app.tasks.redact"

    async def postcheck(self, job_dir: Path, result: ServiceResult) -> None:
        if await asyncio.to_thread(output_is_encrypted, result.output_path):
            raise ServiceError(ErrorCode.TASK_ERROR, ENCRYPTED_OUTPUT_MESSAGE)
