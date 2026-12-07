"""Compression service (design Section 15.3). The work runs in `app.tasks.compress`.

`result_note()` (inherited) returns "no_gain" when the child kept the original bytes.
"""

from __future__ import annotations

from typing import ClassVar

from app.schemas import CompressOptions, StrictModel, TaskType
from app.services.base import BasePdfService
from app.tasks.compress import PRESETS


class CompressService(BasePdfService):
    task_type: ClassVar[TaskType] = TaskType.COMPRESS
    options_model: ClassVar[type[StrictModel]] = CompressOptions
    entrypoint: ClassVar[str] = "app.tasks.compress"

    PRESETS: ClassVar[dict[str, tuple[int, int]]] = PRESETS  # (target_dpi, jpeg_quality)
