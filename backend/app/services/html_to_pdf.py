"""HTML to PDF service (design Section 15.3). The work runs in `app.tasks.html_to_pdf`."""

from __future__ import annotations

from typing import ClassVar

from app.schemas import HtmlToPdfOptions, StrictModel, TaskType
from app.services.base import BasePdfService
from app.storage import INPUT_HTML


class HtmlToPdfService(BasePdfService):
    task_type: ClassVar[TaskType] = TaskType.HTML_TO_PDF
    options_model: ClassVar[type[StrictModel]] = HtmlToPdfOptions
    entrypoint: ClassVar[str] = "app.tasks.html_to_pdf"
    input_filename: ClassVar[str] = INPUT_HTML
