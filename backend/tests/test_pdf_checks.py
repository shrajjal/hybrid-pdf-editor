from __future__ import annotations

from pathlib import Path

import pytest

from app.errors import AppError
from app.pdf_checks import check_pdf_openable
from app.schemas import ErrorCode
from tests.pdfs import make_corrupt_pdf, make_encrypted_pdf, make_pdf


def _write(tmp_path: Path, data: bytes) -> Path:
    p = tmp_path / "input.pdf"
    p.write_bytes(data)
    return p


def test_plain_pdf_passes(tmp_path: Path) -> None:
    check_pdf_openable(_write(tmp_path, make_pdf(pages=3)))


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(make_encrypted_pdf(user_pw="user"), id="user-password"),
        pytest.param(make_encrypted_pdf(user_pw=""), id="owner-password-only"),
    ],
)
def test_encrypted_rejected(tmp_path: Path, data: bytes) -> None:
    with pytest.raises(AppError) as exc:
        check_pdf_openable(_write(tmp_path, data))
    assert exc.value.code == ErrorCode.PDF_ENCRYPTED_UNSUPPORTED
    assert exc.value.http_status == 422


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(make_corrupt_pdf(), id="garbage"),
        pytest.param(make_pdf()[:40], id="truncated"),
        pytest.param(b"", id="empty"),
    ],
)
def test_corrupt_rejected(tmp_path: Path, data: bytes) -> None:
    with pytest.raises(AppError) as exc:
        check_pdf_openable(_write(tmp_path, data))
    assert exc.value.code == ErrorCode.PDF_CORRUPT
    assert exc.value.http_status == 422
