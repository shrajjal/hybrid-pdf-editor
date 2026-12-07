"""SERVICES registry wiring (design Section 15.3): one service per task type, correctly configured."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from app.config import Settings
from app.schemas import OPTIONS_MODEL, TaskType
from app.services import SERVICES
from app.services.base import BasePdfService
from app.services.compress import CompressService
from app.services.html_to_pdf import HtmlToPdfService
from app.services.ocr import OcrService
from app.services.redact import RedactService
from app.storage import INPUT_HTML, INPUT_PDF
from app.tasks._common import ENV_MEMORY_MB

EXPECTED: dict[TaskType, tuple[type[BasePdfService], str, str]] = {
    TaskType.OCR: (OcrService, "app.tasks.ocr", INPUT_PDF),
    TaskType.COMPRESS: (CompressService, "app.tasks.compress", INPUT_PDF),
    TaskType.REDACT: (RedactService, "app.tasks.redact", INPUT_PDF),
    TaskType.HTML_TO_PDF: (HtmlToPdfService, "app.tasks.html_to_pdf", INPUT_HTML),
}


def _make(service_cls: type[BasePdfService], settings: Settings) -> BasePdfService:
    async def never() -> bool:
        return False

    async def beat() -> None:
        return None

    return service_cls(settings, is_cancelled=never, heartbeat=beat)


def test_every_task_type_is_registered() -> None:
    assert set(SERVICES) == set(TaskType)


@pytest.mark.parametrize("task", list(TaskType))
def test_service_configuration(task: TaskType) -> None:
    service_cls, entrypoint, input_name = EXPECTED[task]
    assert SERVICES[task] is service_cls
    assert service_cls.task_type is task
    assert service_cls.entrypoint == entrypoint
    assert service_cls.input_filename == input_name
    assert service_cls.options_model is OPTIONS_MODEL[task]


@pytest.mark.parametrize("task", list(TaskType))
def test_entrypoint_module_loads_without_native_tools(task: TaskType) -> None:
    """Every entrypoint imports cleanly (heavy libraries load lazily) and exposes `run`."""
    module = importlib.import_module(SERVICES[task].entrypoint)
    assert callable(module.run)


@pytest.mark.parametrize("task", list(TaskType))
def test_memory_limits(task: TaskType, settings: Settings, tmp_path: Path) -> None:
    custom = settings.model_copy(update={"worker_memory_limit_mb": 1500, "worker_ocr_memory_limit_mb": 3500})
    service = _make(SERVICES[task], custom)
    expected = 3500 if task is TaskType.OCR else 1500
    assert service.memory_limit_mb() == expected
    assert service._child_env(tmp_path)[ENV_MEMORY_MB] == str(expected)


def test_hook_overrides() -> None:
    """Only OCR adds a precheck (language list) and only redaction adds a postcheck (/Encrypt)."""
    for task, service_cls in SERVICES.items():
        has_precheck = service_cls.precheck is not BasePdfService.precheck
        has_postcheck = service_cls.postcheck is not BasePdfService.postcheck
        assert has_precheck is (task is TaskType.OCR), task
        assert has_postcheck is (task is TaskType.REDACT), task


def test_compress_presets() -> None:
    assert CompressService.PRESETS == {"low": (200, 85), "medium": (150, 70), "high": (100, 50)}
