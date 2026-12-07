"""Metadata-only PDF checks (design Section 6.1, step 10). Shared by the gateway and the worker."""

from __future__ import annotations

from pathlib import Path

import pymupdf

from app.errors import AppError
from app.schemas import ErrorCode

ENCRYPTED_MESSAGE = (
    "Password-protected or encrypted PDFs are not supported. Remove the password and try again."
)
CORRUPT_MESSAGE = "The PDF could not be opened. It may be damaged."


def check_pdf_openable(path: Path) -> None:
    """Raise `422 PDF_ENCRYPTED_UNSUPPORTED` or `422 PDF_CORRUPT`. Blocking: call via run_in_threadpool.

    Reads the trailer and page tree only. Owner-password-only files count as encrypted too:
    v1 never processes an encrypted file, even if it opens without a password.
    """
    # Read in Python so the OS handle is closed before MuPDF runs. On Windows, a failed
    # `pymupdf.open(path)` leaks its file handle, which then blocks deleting the job directory.
    data = path.read_bytes()
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")  # type: ignore[no-untyped-call]
    except Exception:
        raise AppError(ErrorCode.PDF_CORRUPT, 422, CORRUPT_MESSAGE) from None
    try:
        if doc.is_encrypted or doc.needs_pass or (doc.metadata or {}).get("encryption"):
            raise AppError(ErrorCode.PDF_ENCRYPTED_UNSUPPORTED, 422, ENCRYPTED_MESSAGE)
        if doc.page_count < 1:
            raise AppError(ErrorCode.PDF_CORRUPT, 422, CORRUPT_MESSAGE)
    finally:
        doc.close()  # type: ignore[no-untyped-call]
