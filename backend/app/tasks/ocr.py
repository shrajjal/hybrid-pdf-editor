"""OCR child task (design Sections 5.3 and 15.3).

Runs as `python -m app.tasks.ocr <job_dir>`. Adds an invisible text layer with `ocrmypdf`
(Tesseract + Ghostscript). `ocrmypdf` is imported lazily so this module loads on machines without
the native tools, and unit tests can substitute a fake module.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

from app.schemas import ErrorCode, OcrOptions
from app.storage import INPUT_PDF, OPTIONS_JSON
from app.tasks._common import (
    CORRUPT_MESSAGE,
    ENCRYPTED_MESSAGE,
    OUTPUT_TMP,
    TaskFailure,
    open_input_pdf,
    publish_output,
    task_main,
)

OCR_JOBS = 2
NO_LANGUAGE_MESSAGE = "A requested OCR language is not installed."
MISSING_TOOL_MESSAGE = "OCR is not available on this server."
OCR_FAILED_MESSAGE = "OCR could not process this document."
LANGUAGE_HINTS = ("language", "tessdata", "traineddata")


def ocr_kwargs(options: OcrOptions) -> dict[str, Any]:
    return {
        "language": list(options.languages),
        "skip_text": options.mode == "skip_text",
        "force_ocr": options.mode == "force",
        "deskew": options.deskew,
        "optimize": options.optimize,
        "output_type": "pdf",
        "jobs": OCR_JOBS,
        "progress_bar": False,
    }


def _map_ocrmypdf_error(exc: Exception, exceptions: Any) -> TaskFailure | None:
    """Map ocrmypdf's exception classes to catalogue codes. Messages never echo exception text."""

    def is_a(name: str) -> bool:
        cls = getattr(exceptions, name, None)
        return isinstance(cls, type) and isinstance(exc, cls)

    if is_a("EncryptedPdfError"):
        return TaskFailure(ErrorCode.PDF_ENCRYPTED_UNSUPPORTED, ENCRYPTED_MESSAGE)
    if is_a("InputFileError"):
        return TaskFailure(ErrorCode.PDF_CORRUPT, CORRUPT_MESSAGE)
    if is_a("MissingDependencyError"):
        text = str(exc).lower()
        if any(hint in text for hint in LANGUAGE_HINTS):
            return TaskFailure(ErrorCode.OCR_NO_LANGUAGE, NO_LANGUAGE_MESSAGE)
        return TaskFailure(ErrorCode.TASK_ERROR, MISSING_TOOL_MESSAGE)
    if is_a("BadArgsError"):
        # ocrmypdf raises this for unknown languages when Tesseract is present.
        text = str(exc).lower()
        if any(hint in text for hint in LANGUAGE_HINTS):
            return TaskFailure(ErrorCode.OCR_NO_LANGUAGE, NO_LANGUAGE_MESSAGE)
    return None


def run(job_dir: Path) -> None:
    options = OcrOptions.model_validate_json((job_dir / OPTIONS_JSON).read_bytes())
    source = job_dir / INPUT_PDF
    output_tmp = job_dir / OUTPUT_TMP

    open_input_pdf(source).close()  # encrypted / corrupt input fails before Ghostscript starts

    ocrmypdf: Any = importlib.import_module("ocrmypdf")
    try:
        exit_code = ocrmypdf.ocr(str(source), str(output_tmp), **ocr_kwargs(options))
    except Exception as exc:
        mapped = _map_ocrmypdf_error(exc, getattr(ocrmypdf, "exceptions", None))
        if mapped is None:
            raise
        raise mapped from None
    if int(exit_code or 0) != 0 or not output_tmp.is_file():
        raise TaskFailure(ErrorCode.TASK_ERROR, OCR_FAILED_MESSAGE)
    publish_output(job_dir)


if __name__ == "__main__":
    sys.exit(task_main(run))
