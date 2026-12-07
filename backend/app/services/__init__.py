"""Task services (design Section 15.3). The worker looks up `SERVICES[task_type]`."""

from __future__ import annotations

from app.schemas import TaskType
from app.services.base import BasePdfService

# Filled in M4 (OcrService, CompressService, RedactService, HtmlToPdfService). Until then the worker
# fails any job with TASK_ERROR ("not available") instead of running placeholder tasks.
SERVICES: dict[TaskType, type[BasePdfService]] = {}
