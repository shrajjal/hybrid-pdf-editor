"""Redaction child task (`app.tasks.redact`) and RedactService. PyMuPDF runs for real."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pymupdf
import pytest

from app.config import Settings
from app.schemas import ErrorCode
from app.services.base import ServiceError, _Outcome
from app.services.redact import RedactService, output_is_encrypted
from app.storage import OUTPUT_PDF
from app.tasks import redact
from app.tasks._common import OUTPUT_TMP
from tests.pdfs import (
    PUBLIC,
    SECRET,
    canonical_rect,
    expanded_bytes,
    make_corrupt_pdf,
    make_encrypted_pdf,
    make_owner_only_encrypted_pdf,
    make_pdf,
    make_text_pdf,
    page_text,
)
from tests.probe import BACKEND_ROOT, make_task_dir, run_task

mu: Any = pymupdf


def _redact(tmp_path: Path, pdf: bytes, regions: list[dict[str, Any]], **extra: Any) -> tuple[Path, int, Any]:
    job_dir = make_task_dir(tmp_path, {"regions": regions, **extra}, pdf)
    code, error = run_task(redact.run, job_dir)
    return job_dir, code, error


def _contains(haystack: bytes, needle: str) -> bool:
    """PyMuPDF writes simple-font text as hex strings, so look for both spellings."""
    return needle.encode() in haystack or needle.encode().hex().encode() in haystack


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_secret_removed_public_kept(tmp_path: Path, rotation: int) -> None:
    pdf = make_text_pdf(rotation=rotation)
    assert _contains(expanded_bytes(pdf), SECRET)  # the fixture really has the text
    job_dir, code, error = _redact(tmp_path, pdf, [canonical_rect(pdf, 0, SECRET)])
    assert (code, error) == (0, None)

    out = (job_dir / OUTPUT_PDF).read_bytes()
    assert out.startswith(b"%PDF-")
    text = page_text(out)
    assert SECRET not in text
    assert PUBLIC in text
    assert not _contains(out, SECRET)
    assert not _contains(expanded_bytes(out), SECRET)
    assert not (job_dir / OUTPUT_TMP).exists()

    doc = mu.open(stream=out, filetype="pdf")
    assert doc[0].rotation == rotation
    assert doc.page_count == 1
    doc.close()


def test_multiple_pages_and_regions(tmp_path: Path) -> None:
    pdf = make_text_pdf(pages=3)
    regions = [
        canonical_rect(pdf, 0, SECRET),
        canonical_rect(pdf, 2, SECRET),
        canonical_rect(pdf, 2, PUBLIC),
    ]
    job_dir, code, _ = _redact(tmp_path, pdf, regions, fill_color="#ff0000")
    assert code == 0
    out = (job_dir / OUTPUT_PDF).read_bytes()
    assert SECRET not in page_text(out, 0) and PUBLIC in page_text(out, 0)
    assert SECRET in page_text(out, 1) and PUBLIC in page_text(out, 1)  # untouched page
    assert SECRET not in page_text(out, 2) and PUBLIC not in page_text(out, 2)


def test_metadata_is_scrubbed(tmp_path: Path) -> None:
    pdf = make_text_pdf(title="Confidential merger plan")
    job_dir, code, _ = _redact(tmp_path, pdf, [canonical_rect(pdf, 0, SECRET)])
    assert code == 0
    out = (job_dir / OUTPUT_PDF).read_bytes()
    doc = mu.open(stream=out, filetype="pdf")
    assert not (doc.metadata or {}).get("title")
    assert not (doc.metadata or {}).get("author")
    assert not doc.get_xml_metadata()
    doc.close()
    assert b"Confidential merger plan" not in expanded_bytes(out)


def test_page_out_of_range(tmp_path: Path) -> None:
    pdf = make_text_pdf(pages=2)
    region = {"page": 2, "x": 10, "y": 10, "w": 10, "h": 10}
    job_dir, code, error = _redact(tmp_path, pdf, [canonical_rect(pdf, 0, SECRET), region])
    assert code == 1
    assert error is not None and error["code"] == ErrorCode.PAGE_OUT_OF_RANGE
    assert "2" not in error["message"]  # no page numbers or coordinates in messages
    assert not (job_dir / OUTPUT_PDF).exists() and not (job_dir / OUTPUT_TMP).exists()


def test_region_off_the_page_is_skipped(tmp_path: Path) -> None:
    pdf = make_text_pdf()
    off_page = {"page": 0, "x": 5000, "y": 5000, "w": 50, "h": 50}
    job_dir, code, error = _redact(tmp_path, pdf, [off_page, canonical_rect(pdf, 0, SECRET)])
    assert (code, error) == (0, None)
    assert SECRET not in page_text((job_dir / OUTPUT_PDF).read_bytes())


def test_only_empty_regions_still_produce_output(tmp_path: Path) -> None:
    pdf = make_text_pdf()
    job_dir, code, error = _redact(tmp_path, pdf, [{"page": 0, "x": 9000, "y": 1, "w": 5, "h": 5}])
    assert (code, error) == (0, None)
    text = page_text((job_dir / OUTPUT_PDF).read_bytes())
    assert SECRET in text and PUBLIC in text


def test_region_partly_off_page_is_clipped(tmp_path: Path) -> None:
    pdf = make_text_pdf()
    rect = canonical_rect(pdf, 0, SECRET)
    wide = {**rect, "w": 5000.0}  # runs far past the right edge
    job_dir, code, _ = _redact(tmp_path, pdf, [wide])
    assert code == 0
    assert SECRET not in page_text((job_dir / OUTPUT_PDF).read_bytes())


def test_verification_failure_discards_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(redact, "_verify_empty", lambda path, targets: False)
    pdf = make_text_pdf()
    job_dir, code, error = _redact(tmp_path, pdf, [canonical_rect(pdf, 0, SECRET)])
    assert code == 1
    assert error is not None and error["code"] == ErrorCode.REDACTION_VERIFY_FAILED
    assert not (job_dir / OUTPUT_PDF).exists() and not (job_dir / OUTPUT_TMP).exists()


def test_verify_detects_remaining_text(tmp_path: Path) -> None:
    """The real verifier: text inside a target rect on an unredacted file is reported."""
    pdf = make_text_pdf()
    path = tmp_path / "plain.pdf"
    path.write_bytes(pdf)
    r = canonical_rect(pdf, 0, SECRET)
    rect = mu.Rect(r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"])
    assert redact._verify_empty(path, [(0, rect)]) is False


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (make_encrypted_pdf(), ErrorCode.PDF_ENCRYPTED_UNSUPPORTED),
        (make_owner_only_encrypted_pdf(), ErrorCode.PDF_ENCRYPTED_UNSUPPORTED),
        (make_corrupt_pdf(), ErrorCode.PDF_CORRUPT),
    ],
)
def test_bad_input(tmp_path: Path, data: bytes, code: ErrorCode) -> None:
    job_dir, exit_code, error = _redact(tmp_path, data, [{"page": 0, "x": 1, "y": 1, "w": 1, "h": 1}])
    assert exit_code == 1
    assert error is not None and error["code"] == code
    assert not (job_dir / OUTPUT_PDF).exists()


def test_fill_rgb() -> None:
    assert redact._fill_rgb("#000000") == (0.0, 0.0, 0.0)
    assert redact._fill_rgb("#FF8000") == (1.0, 128 / 255, 0.0)


# ---------------------------------------------------------------- service


def test_output_is_encrypted(tmp_path: Path) -> None:
    plain, locked, owner_only = tmp_path / "a.pdf", tmp_path / "b.pdf", tmp_path / "c.pdf"
    plain.write_bytes(make_pdf())
    locked.write_bytes(make_encrypted_pdf())
    owner_only.write_bytes(make_owner_only_encrypted_pdf())
    assert output_is_encrypted(plain) is False
    assert output_is_encrypted(locked) is True
    assert output_is_encrypted(owner_only) is True


def _service(settings: Settings) -> RedactService:
    async def never() -> bool:
        return False

    async def beat() -> None:
        return None

    return RedactService(settings, is_cancelled=never, heartbeat=beat)


async def test_service_end_to_end(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(BACKEND_ROOT))
    pdf = make_text_pdf(rotation=90)
    job_dir = make_task_dir(tmp_path, {"regions": [canonical_rect(pdf, 0, SECRET)]}, pdf)
    result = await _service(settings).run(job_dir)
    assert result.output_path == job_dir / OUTPUT_PDF
    assert result.note is None
    assert SECRET not in page_text(result.output_path.read_bytes())


async def test_service_page_out_of_range(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(BACKEND_ROOT))
    job_dir = make_task_dir(
        tmp_path, {"regions": [{"page": 7, "x": 1, "y": 1, "w": 1, "h": 1}]}, make_text_pdf()
    )
    with pytest.raises(ServiceError) as info:
        await _service(settings).run(job_dir)
    assert info.value.code is ErrorCode.PAGE_OUT_OF_RANGE


async def test_postcheck_rejects_encrypted_output(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If an encrypted output.pdf ever appears, the service fails and removes it."""
    options = {"regions": [{"page": 0, "x": 1, "y": 1, "w": 1, "h": 1}]}
    job_dir = make_task_dir(tmp_path, options, make_pdf())

    async def fake_execute(self: RedactService, jd: Path) -> tuple[int, _Outcome]:
        (jd / OUTPUT_PDF).write_bytes(make_owner_only_encrypted_pdf())
        return 0, _Outcome.EXITED

    monkeypatch.setattr(RedactService, "_execute", fake_execute)
    with pytest.raises(ServiceError) as info:
        await _service(settings).run(job_dir)
    assert info.value.code is ErrorCode.TASK_ERROR
    assert not (job_dir / OUTPUT_PDF).exists()
