"""OCR service (design Section 15.3). The work runs in `app.tasks.ocr`.

`precheck` fails fast with OCR_NO_LANGUAGE when a requested language is not in
`tesseract --list-langs`. The list is read once per worker process and cached.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import ClassVar

from app.schemas import ErrorCode, OcrOptions, StrictModel, TaskType
from app.services.base import BasePdfService, ServiceError

log = logging.getLogger("app.services")

LIST_LANGS_TIMEOUT_SECONDS = 15
_LANG_LINE_RE = re.compile(r"^[a-z]{3}(_[a-z]{2,8})?$")  # same shape as schemas.TesseractLang

NO_LANGUAGE_MESSAGE = "A requested OCR language is not installed."
UNAVAILABLE_MESSAGE = "OCR is not available on this server."


def parse_list_langs(output: str) -> frozenset[str]:
    """Parse `tesseract --list-langs`. The first line is a header; `osd` is not a language."""
    langs = {line.strip() for line in output.splitlines()}
    return frozenset(lang for lang in langs if _LANG_LINE_RE.match(lang) and lang != "osd")


@lru_cache(maxsize=1)
def installed_languages() -> frozenset[str] | None:
    """Installed Tesseract languages, or None if Tesseract can't be run. Cached per process."""
    exe = shutil.which("tesseract")
    if exe is None:
        return None
    try:
        proc = subprocess.run(  # fixed argv, no shell
            [exe, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=LIST_LANGS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        log.warning("could not list Tesseract languages")
        return None
    # Older Tesseract versions print the list on stderr.
    return parse_list_langs(proc.stdout + "\n" + proc.stderr)


class OcrService(BasePdfService):
    task_type: ClassVar[TaskType] = TaskType.OCR
    options_model: ClassVar[type[StrictModel]] = OcrOptions
    entrypoint: ClassVar[str] = "app.tasks.ocr"

    def memory_limit_mb(self) -> int:
        """Ghostscript and Tesseract reserve more address space than the other tasks."""
        return self._settings.worker_ocr_memory_limit_mb

    async def precheck(self, job_dir: Path, options: StrictModel) -> None:
        if not isinstance(options, OcrOptions):  # guaranteed by options_model; narrows the type
            raise TypeError("OcrService expects OcrOptions")
        available = await asyncio.to_thread(installed_languages)
        if available is None:
            raise ServiceError(ErrorCode.TASK_ERROR, UNAVAILABLE_MESSAGE)
        if any(lang not in available for lang in options.languages):
            raise ServiceError(ErrorCode.OCR_NO_LANGUAGE, NO_LANGUAGE_MESSAGE)
