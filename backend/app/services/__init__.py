"""Task services (design Section 15.3). The worker looks up `SERVICES[task_type]`."""

from __future__ import annotations

from app.schemas import TaskType
from app.services.base import BasePdfService
from app.services.compress import CompressService
from app.services.html_to_pdf import HtmlToPdfService
from app.services.ocr import OcrService
from app.services.redact import RedactService

SERVICES: dict[TaskType, type[BasePdfService]] = {
    TaskType.OCR: OcrService,
    TaskType.COMPRESS: CompressService,
    TaskType.REDACT: RedactService,
    TaskType.HTML_TO_PDF: HtmlToPdfService,
}

__all__ = ["SERVICES", "CompressService", "HtmlToPdfService", "OcrService", "RedactService"]
