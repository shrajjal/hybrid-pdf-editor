"""AppError and the handlers that turn every failure into the Section 8.1 envelope."""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.schemas import ErrorBody, ErrorCode, ErrorDetail, ErrorEnvelope

log = logging.getLogger("app.errors")

# Section 8.2: codes the client may retry.
RETRYABLE: frozenset[ErrorCode] = frozenset(
    {
        ErrorCode.RATE_LIMITED,
        ErrorCode.QUEUE_FULL,
        ErrorCode.ENQUEUE_FAILED,
        ErrorCode.JOB_NOT_READY,
        ErrorCode.WORKER_LOST,
    }
)


class AppError(Exception):
    """Raised anywhere in the gateway. Handlers convert it to the ErrorEnvelope."""

    def __init__(
        self,
        code: ErrorCode,
        http_status: int,
        message: str,
        *,
        retryable: bool | None = None,
        details: list[ErrorDetail] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.message = message
        self.retryable = code in RETRYABLE if retryable is None else retryable
        self.details = details
        self.headers = headers


def request_id_of(request: Request) -> str | None:
    rid = getattr(request.state, "request_id", None)
    return rid if isinstance(rid, str) else None


def error_response(
    request: Request,
    status: int,
    code: ErrorCode,
    message: str,
    *,
    retryable: bool | None = None,
    details: list[ErrorDetail] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = ErrorEnvelope(
        error=ErrorBody(
            code=code,
            message=message,
            retryable=code in RETRYABLE if retryable is None else retryable,
            request_id=request_id_of(request),
            details=details,
        )
    )
    out_headers = dict(headers or {})
    rid = request_id_of(request)
    if rid:
        # The 500 handler runs outside the request-ID middleware, so set the header here too.
        out_headers.setdefault("X-Request-ID", rid)
    return JSONResponse(
        status_code=status, content=body.model_dump(mode="json", exclude_none=True), headers=out_headers
    )


def _validation_details(exc: RequestValidationError) -> list[ErrorDetail]:
    details: list[ErrorDetail] = []
    for err in exc.errors():
        loc = [p for p in err.get("loc", ()) if isinstance(p, str | int)]
        details.append(ErrorDetail(loc=loc, msg=str(err.get("msg", "invalid value"))))
    return details


_HTTP_STATUS_CODES: dict[int, ErrorCode] = {
    400: ErrorCode.INVALID_OPTIONS,
    404: ErrorCode.JOB_NOT_FOUND,
    405: ErrorCode.UNKNOWN_TASK_TYPE,
    413: ErrorCode.FILE_TOO_LARGE,
    415: ErrorCode.INVALID_FILE_TYPE,
    422: ErrorCode.INVALID_OPTIONS,
}


def install_exception_handlers(app: FastAPI) -> None:
    """Registers handlers for AppError, RequestValidationError (-> 422 INVALID_OPTIONS),
    StarletteHTTPException, and a catch-all that logs the traceback and returns 500 INTERNAL_ERROR."""

    async def handle_app_error(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, AppError)  # noqa: S101 - registered for AppError only
        return error_response(
            request,
            exc.http_status,
            exc.code,
            exc.message,
            retryable=exc.retryable,
            details=exc.details,
            headers=exc.headers,
        )

    async def handle_validation(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, RequestValidationError)  # noqa: S101
        return error_response(
            request,
            422,
            ErrorCode.INVALID_OPTIONS,
            "The request is missing a field or has an invalid value.",
            details=_validation_details(exc),
        )

    async def handle_http(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, StarletteHTTPException)  # noqa: S101
        code = _HTTP_STATUS_CODES.get(exc.status_code, ErrorCode.INTERNAL_ERROR)
        message = "Not found." if exc.status_code == 404 else "The request could not be processed."
        headers = dict(exc.headers) if exc.headers else None
        return error_response(request, exc.status_code, code, message, headers=headers)

    async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        # Traceback goes to the server log only. The response never includes exception text.
        log.error(
            "unhandled exception",
            exc_info=exc,
            extra={"request_id": request_id_of(request), "path": request.url.path},
        )
        return error_response(
            request, 500, ErrorCode.INTERNAL_ERROR, "Internal server error.", retryable=True
        )

    app.add_exception_handler(AppError, handle_app_error)
    app.add_exception_handler(RequestValidationError, handle_validation)
    app.add_exception_handler(StarletteHTTPException, handle_http)
    app.add_exception_handler(Exception, handle_unexpected)
