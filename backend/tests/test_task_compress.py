"""Compression child task (`app.tasks.compress`) and CompressService. PyMuPDF and pikepdf run for real."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from app.config import Settings
from app.schemas import CompressOptions, ErrorCode
from app.services.base import ServiceError
from app.services.compress import CompressService
from app.storage import INPUT_PDF, OUTPUT_PDF, RESULT_JSON
from app.tasks import compress
from app.tasks._common import OUTPUT_TMP
from tests.pdfs import (
    image_sizes,
    make_corrupt_pdf,
    make_encrypted_pdf,
    make_image_pdf,
    make_text_pdf,
    page_text,
)
from tests.probe import BACKEND_ROOT, make_task_dir, run_task


def _compress(tmp_path: Path, pdf: bytes, **options: object) -> tuple[Path, int, object]:
    job_dir = make_task_dir(tmp_path, dict(options), pdf)
    code, error = run_task(compress.run, job_dir)
    return job_dir, code, error


@pytest.mark.parametrize(("preset", "dpi"), [("low", 200), ("medium", 150), ("high", 100)])
def test_presets_shrink_image_heavy_pdf(tmp_path: Path, preset: str, dpi: int) -> None:
    pdf = make_image_pdf()  # 800 px over 100 pt = 576 DPI
    job_dir, code, error = _compress(tmp_path, pdf, preset=preset)
    assert (code, error) == (0, None)
    out = (job_dir / OUTPUT_PDF).read_bytes()
    assert out.startswith(b"%PDF-")
    assert len(out) < len(pdf)
    assert not (job_dir / RESULT_JSON).exists()  # a real gain, so no note
    ((w, h),) = image_sizes(out)
    expected = int(800 * dpi / 576)
    assert abs(w - expected) <= 2 and abs(h - expected) <= 2
    assert "Image fixture" in page_text(out)
    assert not (job_dir / OUTPUT_TMP).exists()


def test_stronger_presets_give_smaller_files(tmp_path: Path) -> None:
    pdf = make_image_pdf()
    sizes = {}
    for preset in ("low", "medium", "high"):
        job_dir, code, _ = _compress(tmp_path, pdf, preset=preset)
        assert code == 0
        sizes[preset] = (job_dir / OUTPUT_PDF).stat().st_size
    assert sizes["high"] < sizes["medium"] < sizes["low"]


def test_target_dpi_and_quality_override_preset(tmp_path: Path) -> None:
    job_dir, code, _ = _compress(tmp_path, make_image_pdf(), preset="low", target_dpi=72, jpeg_quality=30)
    assert code == 0
    ((w, _),) = image_sizes((job_dir / OUTPUT_PDF).read_bytes())
    assert abs(w - 100) <= 2  # 100 pt at 72 DPI


def test_images_at_or_below_target_are_left_alone(tmp_path: Path) -> None:
    pdf = make_image_pdf(size_px=100, placed_pt=100)  # 72 DPI
    job_dir, code, _ = _compress(tmp_path, pdf, preset="high")
    assert code == 0
    assert image_sizes((job_dir / OUTPUT_PDF).read_bytes()) == [(100, 100)]


def test_soft_mask_images_skipped_unless_high(tmp_path: Path) -> None:
    pdf = make_image_pdf(alpha=True)
    job_dir, code, _ = _compress(tmp_path, pdf, preset="medium")
    assert code == 0
    assert (800, 800) in image_sizes((job_dir / OUTPUT_PDF).read_bytes())

    job_dir, code, _ = _compress(tmp_path, pdf, preset="high")
    assert code == 0
    assert (800, 800) not in image_sizes((job_dir / OUTPUT_PDF).read_bytes())


def test_no_gain_keeps_original_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def bigger(source: Path, output: Path) -> None:
        shutil.copyfile(source, output)
        with output.open("ab") as fh:
            fh.write(b"\n%" + b"x" * 100_000 + b"\n")

    monkeypatch.setattr(compress, "recompress", bigger)
    pdf = make_text_pdf()
    job_dir, code, error = _compress(tmp_path, pdf)
    assert (code, error) == (0, None)
    assert (job_dir / OUTPUT_PDF).read_bytes() == (job_dir / INPUT_PDF).read_bytes() == pdf
    assert json.loads((job_dir / RESULT_JSON).read_text()) == {"note": "no_gain"}


def test_stage_file_is_removed(tmp_path: Path) -> None:
    job_dir, code, _ = _compress(tmp_path, make_text_pdf())
    assert code == 0
    assert not list((job_dir / "tmp").iterdir())


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (make_encrypted_pdf(), ErrorCode.PDF_ENCRYPTED_UNSUPPORTED),
        (make_corrupt_pdf(), ErrorCode.PDF_CORRUPT),
    ],
)
def test_bad_input(tmp_path: Path, data: bytes, code: ErrorCode) -> None:
    job_dir, exit_code, error = _compress(tmp_path, data)
    assert exit_code == 1
    assert isinstance(error, dict) and error["code"] == code
    assert not (job_dir / OUTPUT_PDF).exists()


def test_resolve_settings() -> None:
    assert compress.resolve_settings(CompressOptions()) == (150, 70)
    assert compress.resolve_settings(CompressOptions(preset="high")) == (100, 50)
    assert compress.resolve_settings(CompressOptions(preset="low", target_dpi=300)) == (300, 85)
    assert compress.resolve_settings(CompressOptions(jpeg_quality=20)) == (150, 20)
    assert CompressService.PRESETS == compress.PRESETS


# ---------------------------------------------------------------- service


def _service(settings: Settings) -> CompressService:
    async def never() -> bool:
        return False

    async def beat() -> None:
        return None

    return CompressService(settings, is_cancelled=never, heartbeat=beat)


async def test_service_end_to_end(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(BACKEND_ROOT))
    pdf = make_image_pdf()
    job_dir = make_task_dir(tmp_path, {"preset": "medium"}, pdf)
    result = await _service(settings).run(job_dir)
    assert result.output_bytes < len(pdf)
    assert result.note is None


async def test_service_encrypted_input(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(BACKEND_ROOT))
    job_dir = make_task_dir(tmp_path, {}, make_encrypted_pdf())
    with pytest.raises(ServiceError) as info:
        await _service(settings).run(job_dir)
    assert info.value.code is ErrorCode.PDF_ENCRYPTED_UNSUPPORTED
