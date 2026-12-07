"""HTML to PDF child task (design Sections 5.3 and 15.3).

Runs as `python -m app.tasks.html_to_pdf <job_dir>`. The HTML is untrusted: the URL fetcher refuses
everything except `data:` URLs, so no network or local file is ever read.

WeasyPrint is imported lazily, so this module (and `check_url_allowed`) loads without the native
Pango libraries. WeasyPrint 70 requires a `URLFetcher` subclass rather than a plain function: it
asserts on the response type and reads `_fail_on_errors` from the fetcher.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

from app.config import MIB
from app.schemas import ErrorCode, HtmlToPdfOptions
from app.storage import INPUT_HTML, OPTIONS_JSON
from app.tasks._common import OUTPUT_TMP, TaskFailure, publish_output, task_main

MAX_INPUT_BYTES = 5 * MIB
MAX_OUTPUT_BYTES = 100 * MIB
ALLOWED_SCHEME = "data"

INPUT_TOO_LARGE_MESSAGE = "The HTML is larger than the 5 MB limit."
OUTPUT_TOO_LARGE_MESSAGE = "The generated PDF is too large."
NOT_UTF8_MESSAGE = "The HTML must be UTF-8 text."
RENDER_FAILED_MESSAGE = "The HTML could not be rendered."


def check_url_allowed(url: str) -> None:
    """Raise `ValueError` unless `url` is a `data:` URL.

    `http`, `https`, `file`, `ftp`, scheme-relative and relative URLs, and every other scheme are
    refused. Leading whitespace and letter case can't be used to sneak past the check.
    """
    scheme, sep, _ = url.partition(":")
    if not sep or scheme != scheme.strip() or scheme.lower() != ALLOWED_SCHEME:
        raise ValueError("blocked URL")


def make_deny_fetcher(weasyprint: Any) -> Any:
    """Build the fetcher on the real (lazily imported) WeasyPrint `URLFetcher` class."""
    base: Any = weasyprint.urls.URLFetcher

    class DenyFetcher(base):  # type: ignore[misc]
        def fetch(self, url: str, headers: Any = None) -> Any:
            check_url_allowed(url)
            return super().fetch(url, headers)

    # allowed_protocols is WeasyPrint's own allow-list; check_url_allowed runs before it.
    # Errors are not fatal: a blocked image or stylesheet is skipped and rendering continues.
    return DenyFetcher(allowed_protocols=(ALLOWED_SCHEME,), allow_redirects=False, fail_on_errors=False)


def build_stylesheet(options: HtmlToPdfOptions) -> str:
    """The `@page` rule plus the optional base font rule. Option values are validated enums,
    numbers, or `[A-Za-z0-9 -]` names (schemas.py), so nothing here can break out of the CSS."""
    orientation = " landscape" if options.landscape else ""
    css = f"@page {{ size: {options.page_size}{orientation}; margin: {options.margin_mm:g}mm }}\n"
    if options.base_font:
        css += f'body {{ font-family: "{options.base_font}", sans-serif }}\n'
    return css


def render(html: str, stylesheet: str, output: Path) -> None:
    weasyprint: Any = importlib.import_module("weasyprint")
    importlib.import_module("weasyprint.urls")
    fetcher = make_deny_fetcher(weasyprint)
    # string= with no base_url: relative URLs can't resolve to the job directory.
    document = weasyprint.HTML(string=html, base_url=None, url_fetcher=fetcher)
    document.write_pdf(str(output), stylesheets=[weasyprint.CSS(string=stylesheet, url_fetcher=fetcher)])


def run(job_dir: Path) -> None:
    options = HtmlToPdfOptions.model_validate_json((job_dir / OPTIONS_JSON).read_bytes())
    source = job_dir / INPUT_HTML
    if source.stat().st_size > MAX_INPUT_BYTES:
        raise TaskFailure(ErrorCode.FILE_TOO_LARGE, INPUT_TOO_LARGE_MESSAGE)
    try:
        html = source.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise TaskFailure(ErrorCode.INVALID_FILE_TYPE, NOT_UTF8_MESSAGE) from None

    output_tmp = job_dir / OUTPUT_TMP
    render(html, build_stylesheet(options), output_tmp)
    if not output_tmp.is_file():
        raise TaskFailure(ErrorCode.TASK_ERROR, RENDER_FAILED_MESSAGE)
    if output_tmp.stat().st_size > MAX_OUTPUT_BYTES:
        raise TaskFailure(ErrorCode.FILE_TOO_LARGE, OUTPUT_TOO_LARGE_MESSAGE)
    publish_output(job_dir)


if __name__ == "__main__":
    sys.exit(task_main(run))
