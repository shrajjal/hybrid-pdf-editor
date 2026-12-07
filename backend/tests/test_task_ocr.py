"""OCR child task (`app.tasks.ocr`) and OcrService.

ocrmypdf needs Tesseract and Ghostscript, which local Windows machines don't have, so the child is
tested against a fake `ocrmypdf` module. The encrypted and corrupt input checks use PyMuPDF for real.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.schemas import ErrorCode, OcrOptions
from app.services import ocr as ocr_service
from app.services.base import ServiceError
from app.services.ocr import OcrService, installed_languages, parse_list_langs
from app.storage import INPUT_PDF, OUTPUT_PDF
from app.tasks import ocr
from app.tasks._common import ENV_MEMORY_MB, OUTPUT_TMP
from tests.pdfs import (
    SCANNED_WORDS,
    make_corrupt_pdf,
    make_encrypted_pdf,
    make_owner_only_encrypted_pdf,
    make_pdf,
    make_scanned_pdf,
    page_text,
)
from tests.probe import BACKEND_ROOT, make_task_dir, run_task

# Real OCR needs Tesseract (and Ghostscript): present in the Docker image, absent on Windows dev.
requires_tesseract = pytest.mark.skipif(
    shutil.which("tesseract") is None, reason="Tesseract is not installed (runs in Docker)"
)

# ---------------------------------------------------------------- fake ocrmypdf


class FakeOcrmypdf:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.raise_exc: BaseException | None = None
        self.exit_code = 0
        self.output = make_pdf(text="OCR layer")

        exceptions = types.ModuleType("ocrmypdf.exceptions")
        for name in ("EncryptedPdfError", "InputFileError", "MissingDependencyError", "BadArgsError"):
            setattr(exceptions, name, type(name, (Exception,), {}))
        self.exceptions: Any = exceptions

        fake = self

        def run_ocr(input_file: str, output_file: str, **kwargs: Any) -> int:
            fake.calls.append((input_file, output_file, kwargs))
            if fake.raise_exc is not None:
                raise fake.raise_exc
            Path(output_file).write_bytes(fake.output)
            return fake.exit_code

        self.module: Any = types.ModuleType("ocrmypdf")
        self.module.ocr = run_ocr
        self.module.exceptions = exceptions


@pytest.fixture
def fake_ocr(monkeypatch: pytest.MonkeyPatch) -> FakeOcrmypdf:
    fake = FakeOcrmypdf()
    monkeypatch.setitem(sys.modules, "ocrmypdf", fake.module)
    monkeypatch.setitem(sys.modules, "ocrmypdf.exceptions", fake.exceptions)
    return fake


@pytest.fixture(autouse=True)
def clear_language_cache() -> Iterator[None]:
    installed_languages.cache_clear()
    yield
    installed_languages.cache_clear()


# ---------------------------------------------------------------- child task


def test_ocr_success(tmp_path: Path, fake_ocr: FakeOcrmypdf) -> None:
    options = {"languages": ["eng", "deu"], "mode": "force", "optimize": 2}
    job_dir = make_task_dir(tmp_path, options, make_pdf())
    code, error = run_task(ocr.run, job_dir)
    assert (code, error) == (0, None)
    assert (job_dir / OUTPUT_PDF).read_bytes() == fake_ocr.output
    assert not (job_dir / OUTPUT_TMP).exists()

    ((src, dst, kwargs),) = fake_ocr.calls
    assert src == str(job_dir / INPUT_PDF)
    assert dst == str(job_dir / OUTPUT_TMP)
    assert kwargs == {
        "language": ["eng", "deu"],
        "skip_text": False,
        "force_ocr": True,
        "deskew": True,
        "optimize": 2,
        "output_type": "pdf",
        "jobs": 2,
        "progress_bar": False,
    }


def test_default_mode_is_skip_text() -> None:
    kwargs = ocr.ocr_kwargs(OcrOptions())
    assert kwargs["skip_text"] is True and kwargs["force_ocr"] is False
    assert kwargs["language"] == ["eng"]


@pytest.mark.parametrize("data", [make_encrypted_pdf(), make_owner_only_encrypted_pdf()])
def test_encrypted_input_rejected_before_ocr(tmp_path: Path, fake_ocr: FakeOcrmypdf, data: bytes) -> None:
    job_dir = make_task_dir(tmp_path, {}, data)
    code, error = run_task(ocr.run, job_dir)
    assert code == 1
    assert error is not None and error["code"] == ErrorCode.PDF_ENCRYPTED_UNSUPPORTED
    assert fake_ocr.calls == []


def test_corrupt_input_rejected_before_ocr(tmp_path: Path, fake_ocr: FakeOcrmypdf) -> None:
    job_dir = make_task_dir(tmp_path, {}, make_corrupt_pdf())
    code, error = run_task(ocr.run, job_dir)
    assert code == 1
    assert error is not None and error["code"] == ErrorCode.PDF_CORRUPT
    assert fake_ocr.calls == []


@pytest.mark.parametrize(
    ("exc_name", "text", "expected"),
    [
        ("EncryptedPdfError", "", ErrorCode.PDF_ENCRYPTED_UNSUPPORTED),
        ("InputFileError", "bad", ErrorCode.PDF_CORRUPT),
        (
            "MissingDependencyError",
            "OCR engine does not have language data for: xyz",
            ErrorCode.OCR_NO_LANGUAGE,
        ),
        ("MissingDependencyError", "Could not find program 'gs'", ErrorCode.TASK_ERROR),
        ("BadArgsError", "language pack 'xyz' is not installed", ErrorCode.OCR_NO_LANGUAGE),
    ],
)
def test_ocrmypdf_errors_are_mapped(
    tmp_path: Path, fake_ocr: FakeOcrmypdf, exc_name: str, text: str, expected: ErrorCode
) -> None:
    fake_ocr.raise_exc = getattr(fake_ocr.exceptions, exc_name)(text)
    job_dir = make_task_dir(tmp_path, {}, make_pdf())
    code, error = run_task(ocr.run, job_dir)
    assert code == 1
    assert error is not None and error["code"] == expected
    if text:
        assert text not in error["message"]  # exception text is never shown
    assert not (job_dir / OUTPUT_PDF).exists()


def test_unmapped_error_is_task_error(tmp_path: Path, fake_ocr: FakeOcrmypdf) -> None:
    fake_ocr.raise_exc = RuntimeError("document text leaked")
    job_dir = make_task_dir(tmp_path, {}, make_pdf())
    code, error = run_task(ocr.run, job_dir)
    assert code == 1
    assert error is not None and error["code"] == ErrorCode.TASK_ERROR
    assert error.get("detail") == "RuntimeError"
    assert "leaked" not in error["message"]


def test_nonzero_exit_code_is_task_error(tmp_path: Path, fake_ocr: FakeOcrmypdf) -> None:
    fake_ocr.exit_code = 15
    job_dir = make_task_dir(tmp_path, {}, make_pdf())
    code, error = run_task(ocr.run, job_dir)
    assert code == 1
    assert error is not None and error["code"] == ErrorCode.TASK_ERROR
    assert not (job_dir / OUTPUT_PDF).exists() and not (job_dir / OUTPUT_TMP).exists()


# ---------------------------------------------------------------- service


def _service(settings: Settings) -> OcrService:
    async def never() -> bool:
        return False

    async def beat() -> None:
        return None

    return OcrService(settings, is_cancelled=never, heartbeat=beat)


def test_parse_list_langs() -> None:
    output = (
        'List of available languages in "/usr/share/tesseract-ocr/5/tessdata/" (4):\neng\ndeu\nosd\nchi_sim\n'
    )
    assert parse_list_langs(output) == frozenset({"eng", "deu", "chi_sim"})
    assert parse_list_langs("") == frozenset()


def test_memory_limit_uses_ocr_setting(settings: Settings, tmp_path: Path) -> None:
    custom = settings.model_copy(update={"worker_memory_limit_mb": 1000, "worker_ocr_memory_limit_mb": 3000})
    service = _service(custom)
    assert service.memory_limit_mb() == 3000
    assert service._child_env(tmp_path)[ENV_MEMORY_MB] == "3000"


async def test_precheck_accepts_installed_languages(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ocr_service, "installed_languages", lambda: frozenset({"eng", "deu"}))
    await _service(settings).precheck(tmp_path, OcrOptions(languages=["eng", "deu"]))


async def test_precheck_missing_language(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ocr_service, "installed_languages", lambda: frozenset({"eng"}))
    with pytest.raises(ServiceError) as info:
        await _service(settings).precheck(tmp_path, OcrOptions(languages=["eng", "fra"]))
    assert info.value.code is ErrorCode.OCR_NO_LANGUAGE
    assert "fra" not in info.value.message


async def test_precheck_without_tesseract(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ocr_service, "installed_languages", lambda: None)
    with pytest.raises(ServiceError) as info:
        await _service(settings).precheck(tmp_path, OcrOptions())
    assert info.value.code is ErrorCode.TASK_ERROR


async def test_run_fails_fast_without_spawning(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ocr_service, "installed_languages", lambda: frozenset({"eng"}))

    async def must_not_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("precheck should have failed first")

    monkeypatch.setattr(OcrService, "_execute", must_not_spawn)
    job_dir = make_task_dir(tmp_path, {"languages": ["xyz"]}, make_pdf())
    with pytest.raises(ServiceError) as info:
        await _service(settings).run(job_dir)
    assert info.value.code is ErrorCode.OCR_NO_LANGUAGE


def test_installed_languages_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        listing = "List of available languages (2):\neng\nosd\n"
        return subprocess.CompletedProcess(argv, 0, stdout=listing, stderr="")

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert installed_languages() == frozenset({"eng"})
    assert installed_languages() == frozenset({"eng"})
    assert calls == [["/usr/bin/tesseract", "--list-langs"]]


def test_installed_languages_without_tesseract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert installed_languages() is None


# ---------------------------------------------------------------- real OCR (Docker / Linux)


def test_scanned_fixture_has_no_text_layer() -> None:
    assert page_text(make_scanned_pdf()).strip() == ""


@requires_tesseract
@pytest.mark.parametrize(("deskew", "optimize"), [(False, 0), (True, 1), (False, 2)])
async def test_real_ocr_adds_searchable_text(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deskew: bool, optimize: int
) -> None:
    """Scanned page -> real OcrService child -> output has the words as extractable text.

    deskew=True checks ocrmypdf's deskew dependency; optimize=2 checks that pngquant is installed.
    """
    monkeypatch.setenv("PYTHONPATH", str(BACKEND_ROOT))
    options = {"languages": ["eng"], "deskew": deskew, "optimize": optimize}
    job_dir = make_task_dir(tmp_path, options, make_scanned_pdf())
    result = await _service(settings).run(job_dir)
    assert result.output_path.read_bytes().startswith(b"%PDF-")
    text = page_text(result.output_path.read_bytes()).upper()
    for word in SCANNED_WORDS:
        assert word in text, (word, text)
