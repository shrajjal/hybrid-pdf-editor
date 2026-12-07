"""HTML to PDF child task (`app.tasks.html_to_pdf`) and HtmlToPdfService.

WeasyPrint needs native Pango libraries that local Windows machines don't have, so most tests use a
fake `weasyprint` module. One test renders for real and is skipped when WeasyPrint can't load.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.schemas import ErrorCode, HtmlToPdfOptions
from app.services.html_to_pdf import HtmlToPdfService
from app.storage import INPUT_HTML, OUTPUT_PDF
from app.tasks import html_to_pdf
from app.tasks._common import OUTPUT_TMP
from tests.pdfs import HOSTILE_HTML, HOSTILE_URLS, SAMPLE_HTML, TINY_PNG_DATA_URL, make_pdf
from tests.probe import make_task_dir, run_task

# ---------------------------------------------------------------- URL policy


@pytest.mark.parametrize(
    "url",
    [
        *HOSTILE_URLS,
        "HTTP://EXAMPLE.INVALID/",
        "file:C:/Windows/win.ini",
        "//example.invalid/x.png",
        "relative/secret.png",
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        " data:text/plain,hi",
        "javascript:alert(1)",
        "gopher://example.invalid/",
        "",
    ],
)
def test_blocked_urls(url: str) -> None:
    with pytest.raises(ValueError):
        html_to_pdf.check_url_allowed(url)


@pytest.mark.parametrize("url", [TINY_PNG_DATA_URL, "data:,hello", "DATA:text/css,body{}"])
def test_data_urls_allowed(url: str) -> None:
    html_to_pdf.check_url_allowed(url)


# ---------------------------------------------------------------- fake WeasyPrint


class FakeURLFetcher:
    """Mimics weasyprint.urls.URLFetcher: records constructor kwargs; fetch returns a marker."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.fetched: list[str] = []

    def fetch(self, url: str, headers: Any = None) -> Any:
        self.fetched.append(url)
        return ("fetched", url)


class FakeWeasy:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fetch_results: dict[str, str] = {}
        self.output = make_pdf()
        fake = self

        class HTML:
            def __init__(self, **kwargs: Any) -> None:
                fake.calls.append({"html": kwargs})
                self.kwargs = kwargs

            def write_pdf(self, target: str, stylesheets: list[Any]) -> None:
                fetcher = self.kwargs["url_fetcher"]
                for url in (*HOSTILE_URLS, TINY_PNG_DATA_URL):
                    try:
                        fetcher.fetch(url)
                        fake.fetch_results[url] = "fetched"
                    except ValueError:
                        fake.fetch_results[url] = "blocked"
                fake.calls[-1]["stylesheets"] = stylesheets
                Path(target).write_bytes(fake.output)

        class CSS:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs

        self.module = types.ModuleType("weasyprint")
        self.module.HTML = HTML  # type: ignore[attr-defined]
        self.module.CSS = CSS  # type: ignore[attr-defined]
        self.urls = types.ModuleType("weasyprint.urls")
        self.urls.URLFetcher = FakeURLFetcher  # type: ignore[attr-defined]
        self.module.urls = self.urls  # type: ignore[attr-defined]


@pytest.fixture
def weasy(monkeypatch: pytest.MonkeyPatch) -> FakeWeasy:
    fake = FakeWeasy()
    monkeypatch.setitem(sys.modules, "weasyprint", fake.module)
    monkeypatch.setitem(sys.modules, "weasyprint.urls", fake.urls)
    return fake


def _html_job(tmp_path: Path, html: str | bytes, **options: Any) -> Path:
    data = html.encode("utf-8") if isinstance(html, str) else html
    return make_task_dir(tmp_path, dict(options), data, INPUT_HTML)


def test_renders_with_page_options(tmp_path: Path, weasy: FakeWeasy) -> None:
    job_dir = _html_job(tmp_path, SAMPLE_HTML, page_size="Letter", margin_mm=10, landscape=True)
    code, error = run_task(html_to_pdf.run, job_dir)
    assert (code, error) == (0, None)
    assert (job_dir / OUTPUT_PDF).read_bytes() == weasy.output
    assert not (job_dir / OUTPUT_TMP).exists()

    (call,) = weasy.calls
    assert call["html"]["string"] == SAMPLE_HTML
    assert call["html"]["base_url"] is None  # relative URLs never resolve to the job directory
    (sheet,) = call["stylesheets"]
    assert "size: Letter landscape" in sheet.kwargs["string"]
    assert "margin: 10mm" in sheet.kwargs["string"]
    assert sheet.kwargs["url_fetcher"] is call["html"]["url_fetcher"]


def test_fetcher_blocks_everything_but_data(tmp_path: Path, weasy: FakeWeasy) -> None:
    job_dir = _html_job(tmp_path, HOSTILE_HTML)
    code, _ = run_task(html_to_pdf.run, job_dir)
    assert code == 0
    for url in HOSTILE_URLS:
        assert weasy.fetch_results[url] == "blocked", url
    assert weasy.fetch_results[TINY_PNG_DATA_URL] == "fetched"
    fetcher = weasy.calls[0]["html"]["url_fetcher"]
    assert fetcher.fetched == [TINY_PNG_DATA_URL]  # nothing else reached the base fetcher
    assert fetcher.kwargs["allowed_protocols"] == ("data",)
    assert fetcher.kwargs["allow_redirects"] is False
    assert fetcher.kwargs["fail_on_errors"] is False


def test_input_size_cap(tmp_path: Path, weasy: FakeWeasy, monkeypatch: pytest.MonkeyPatch) -> None:
    assert html_to_pdf.MAX_INPUT_BYTES == 5 * 1024 * 1024
    monkeypatch.setattr(html_to_pdf, "MAX_INPUT_BYTES", 100)
    job_dir = _html_job(tmp_path, "<p>" + "x" * 200 + "</p>")
    code, error = run_task(html_to_pdf.run, job_dir)
    assert code == 1
    assert error is not None and error["code"] == ErrorCode.FILE_TOO_LARGE
    assert weasy.calls == []


def test_output_size_cap(tmp_path: Path, weasy: FakeWeasy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(html_to_pdf, "MAX_OUTPUT_BYTES", 10)
    job_dir = _html_job(tmp_path, SAMPLE_HTML)
    code, error = run_task(html_to_pdf.run, job_dir)
    assert code == 1
    assert error is not None and error["code"] == ErrorCode.FILE_TOO_LARGE
    assert not (job_dir / OUTPUT_PDF).exists() and not (job_dir / OUTPUT_TMP).exists()


def test_non_utf8_input(tmp_path: Path, weasy: FakeWeasy) -> None:
    job_dir = _html_job(tmp_path, b"<p>\xff\xfe</p>")
    code, error = run_task(html_to_pdf.run, job_dir)
    assert code == 1
    assert error is not None and error["code"] == ErrorCode.INVALID_FILE_TYPE


def test_render_crash_is_task_error(
    tmp_path: Path, weasy: FakeWeasy, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(html: str, stylesheet: str, output: Path) -> None:
        output.write_bytes(b"partial")
        raise RuntimeError("secret html content")

    monkeypatch.setattr(html_to_pdf, "render", boom)
    job_dir = _html_job(tmp_path, SAMPLE_HTML)
    code, error = run_task(html_to_pdf.run, job_dir)
    assert code == 1
    assert error is not None and error["code"] == ErrorCode.TASK_ERROR
    assert "secret" not in error["message"]
    assert not (job_dir / OUTPUT_TMP).exists()


def test_build_stylesheet() -> None:
    css = html_to_pdf.build_stylesheet(HtmlToPdfOptions())
    assert css.startswith("@page { size: A4; margin: 15mm }")
    assert "font-family" not in css
    css = html_to_pdf.build_stylesheet(HtmlToPdfOptions(page_size="A5", margin_mm=0, base_font="DejaVu Sans"))
    assert "size: A5;" in css and "margin: 0mm" in css
    assert 'body { font-family: "DejaVu Sans", sans-serif }' in css


# ---------------------------------------------------------------- real WeasyPrint (Docker / Linux)


def _real_weasyprint() -> Any:
    try:
        import weasyprint
    except (ImportError, OSError):  # OSError: Pango/GObject libraries missing (Windows)
        pytest.skip("WeasyPrint native libraries are not installed")
    return weasyprint


def test_real_render_without_fetching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    weasyprint = _real_weasyprint()
    seen: list[str] = []
    original = html_to_pdf.check_url_allowed

    def spy(url: str) -> None:
        seen.append(url)
        original(url)

    monkeypatch.setattr(html_to_pdf, "check_url_allowed", spy)

    def no_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("WeasyPrint tried to open a URL")

    monkeypatch.setattr(weasyprint.urls.request.OpenerDirector, "open", no_network, raising=False)
    job_dir = _html_job(tmp_path, HOSTILE_HTML)
    code, error = run_task(html_to_pdf.run, job_dir)
    assert (code, error) == (0, None)
    assert (job_dir / OUTPUT_PDF).read_bytes().startswith(b"%PDF-")
    assert any(u.startswith("http") for u in seen)
    assert any(u.startswith("file") for u in seen)


# ---------------------------------------------------------------- service


def test_service_wiring(settings: Settings) -> None:
    assert HtmlToPdfService.entrypoint == "app.tasks.html_to_pdf"
    assert HtmlToPdfService.input_filename == INPUT_HTML
    assert HtmlToPdfService.options_model is HtmlToPdfOptions
