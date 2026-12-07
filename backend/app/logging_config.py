"""Structured JSON logs. Only allow-listed fields are emitted, so document content,
file names, options, and redaction coordinates cannot leak through `extra=`."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

ALLOWED_EXTRA_FIELDS = (
    "request_id",
    "job_id",
    "task_type",
    "status",
    "status_code",
    "method",
    "path",
    "duration_ms",
    "input_bytes",
    "error_code",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat().replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for field in ALLOWED_EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                entry[field] = value
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    if any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)  # append: keep handlers installed by the host (uvicorn, pytest)
    root.setLevel(level)
