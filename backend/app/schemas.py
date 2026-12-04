"""Request options, job status, and the unified error envelope."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

# ---------------------------------------------------------------- enums


class TaskType(StrEnum):
    OCR = "ocr"
    COMPRESS = "compress"
    REDACT = "redact"
    HTML_TO_PDF = "html-to-pdf"


class JobStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class ErrorCode(StrEnum):
    UNKNOWN_TASK_TYPE = "UNKNOWN_TASK_TYPE"
    INVALID_JOB_ID = "INVALID_JOB_ID"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    INVALID_FILE_TYPE = "INVALID_FILE_TYPE"
    INVALID_OPTIONS = "INVALID_OPTIONS"
    PDF_ENCRYPTED_UNSUPPORTED = "PDF_ENCRYPTED_UNSUPPORTED"
    PDF_CORRUPT = "PDF_CORRUPT"
    RATE_LIMITED = "RATE_LIMITED"
    QUEUE_FULL = "QUEUE_FULL"
    ENQUEUE_FAILED = "ENQUEUE_FAILED"
    JOB_NOT_FOUND = "JOB_NOT_FOUND"
    JOB_EXPIRED = "JOB_EXPIRED"
    JOB_NOT_READY = "JOB_NOT_READY"
    JOB_FAILED = "JOB_FAILED"
    JOB_CANCELLED = "JOB_CANCELLED"
    PAGE_OUT_OF_RANGE = "PAGE_OUT_OF_RANGE"
    OCR_NO_LANGUAGE = "OCR_NO_LANGUAGE"
    REDACTION_VERIFY_FAILED = "REDACTION_VERIFY_FAILED"
    TIMEOUT = "TIMEOUT"
    OUT_OF_MEMORY = "OUT_OF_MEMORY"
    WORKER_LOST = "WORKER_LOST"
    TASK_ERROR = "TASK_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


# ---------------------------------------------------------------- shared types

HexColor = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
TesseractLang = Annotated[str, StringConstraints(pattern=r"^[a-z]{3}(_[a-z]{2,8})?$")]
FontFamilyName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9 \-]{1,64}$")]
NonNegativePt = Annotated[float, Field(ge=0, allow_inf_nan=False)]
PositivePt = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------------------------------------------------------------- per-task options


class OcrOptions(StrictModel):
    languages: list[TesseractLang] = Field(default_factory=lambda: ["eng"], min_length=1, max_length=5)
    mode: Literal["skip_text", "force"] = "skip_text"
    deskew: bool = True
    optimize: Literal[0, 1, 2, 3] = 1


class CompressOptions(StrictModel):
    preset: Literal["low", "medium", "high"] = "medium"
    target_dpi: int | None = Field(default=None, ge=72, le=600)  # overrides the preset
    jpeg_quality: int | None = Field(default=None, ge=20, le=95)  # overrides the preset


class RedactRegion(StrictModel):
    """Canonical space: PDF points, 72 DPI, top-left origin, unrotated page."""

    page: int = Field(ge=0)  # 0-based index in the uploaded file
    x: NonNegativePt
    y: NonNegativePt
    w: PositivePt
    h: PositivePt


class RedactOptions(StrictModel):
    regions: list[RedactRegion] = Field(min_length=1, max_length=5000)
    fill_color: HexColor = "#000000"


class HtmlToPdfOptions(StrictModel):
    page_size: Literal["A3", "A4", "A5", "Letter", "Legal"] = "A4"
    margin_mm: float = Field(default=15.0, ge=0, le=50, allow_inf_nan=False)
    landscape: bool = False
    base_font: FontFamilyName | None = None  # must be an installed system font


OPTIONS_MODEL: dict[TaskType, type[StrictModel]] = {
    TaskType.OCR: OcrOptions,
    TaskType.COMPRESS: CompressOptions,
    TaskType.REDACT: RedactOptions,
    TaskType.HTML_TO_PDF: HtmlToPdfOptions,
}

# ---------------------------------------------------------------- error envelope


class ErrorDetail(BaseModel):
    loc: list[str | int] = Field(default_factory=list)
    msg: str


class ErrorBody(BaseModel):
    code: ErrorCode
    message: str  # safe to display: no paths, traces, or document content
    retryable: bool = False
    request_id: str | None = None
    details: list[ErrorDetail] | None = None


class ErrorEnvelope(BaseModel):
    error: ErrorBody


# ---------------------------------------------------------------- job responses


class JobCreatedResponse(BaseModel):
    job_id: str
    status: Literal[JobStatus.QUEUED] = JobStatus.QUEUED


class JobError(BaseModel):
    code: ErrorCode
    message: str
    retryable: bool = False


class JobStatusResponse(BaseModel):
    job_id: str
    task_type: TaskType
    status: JobStatus
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    expires_at: datetime
    result_url: str | None = None  # set only when status == completed
    output_bytes: int | None = None
    note: str | None = None  # e.g. "no_gain" for compress
    error: JobError | None = None  # set only when status == failed
