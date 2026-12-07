"""True redaction child task (design Sections 5.3 and 15.3).

Runs as `python -m app.tasks.redact <job_dir>`. Content under each region is removed, not painted
over, and the saved file is re-read to prove it. Region coordinates, page numbers, and extracted
text are never logged or put in an error message.
"""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from app.schemas import ErrorCode, RedactOptions
from app.storage import INPUT_PDF, OPTIONS_JSON
from app.tasks._common import (
    OUTPUT_TMP,
    TaskFailure,
    discard_output,
    open_input_pdf,
    publish_output,
    task_main,
)

PAGE_OUT_OF_RANGE_MESSAGE = "A redaction region refers to a page that does not exist."
VERIFY_FAILED_MESSAGE = "Redaction could not be verified. No result was produced."


def _fill_rgb(hex_color: str) -> tuple[float, float, float]:
    """`#rrggbb` to the 0..1 floats PyMuPDF expects."""
    r, g, b = (int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5))
    return r, g, b


def _redaction_flags(mu: Any) -> dict[str, int]:
    """`apply_redactions` options: blank image pixels, remove touched line art, remove text.

    The design text says `PDF_REDACT_LINE_ART_IF_TOUCHED`; PyMuPDF's real name is
    `PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED`. `text=` only exists in newer PyMuPDF versions, and
    removing text is the default when it is absent.
    """
    flags: dict[str, int] = {
        "images": mu.PDF_REDACT_IMAGE_PIXELS,
        "graphics": mu.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
    }
    text_remove = getattr(mu, "PDF_REDACT_TEXT_REMOVE", None)
    if text_remove is not None:
        flags["text"] = text_remove
    return flags


def run(job_dir: Path) -> None:
    import pymupdf

    mu: Any = pymupdf
    options = RedactOptions.model_validate_json((job_dir / OPTIONS_JSON).read_bytes())
    output_tmp = job_dir / OUTPUT_TMP

    doc = open_input_pdf(job_dir / INPUT_PDF)
    targets: list[tuple[int, Any]] = []  # (page index, rect in rotated page space) for verification
    try:
        # 1. Every page index must exist before anything is changed.
        if any(region.page >= doc.page_count for region in options.regions):
            raise TaskFailure(ErrorCode.PAGE_OUT_OF_RANGE, PAGE_OUT_OF_RANGE_MESSAGE)

        # 2. Per page: clip the canonical (unrotated, top-left) rects to the page and redact.
        # The page is set to rotation 0 while this runs, so canonical, annotation, and text
        # coordinates are the same space and no rotation matrix is needed. The original
        # /Rotate is restored afterwards, so the output renders exactly like the input.
        by_page: dict[int, list[Any]] = defaultdict(list)
        for region in options.regions:
            by_page[region.page].append(region)
        fill = _fill_rgb(options.fill_color)
        for page_index in sorted(by_page):
            page = doc[page_index]
            original_rotation = page.rotation
            if original_rotation:
                page.set_rotation(0)
            try:
                bounds = page.rect
                added = 0
                for region in by_page[page_index]:
                    rect = mu.Rect(region.x, region.y, region.x + region.w, region.y + region.h)
                    rect.intersect(bounds)
                    if rect.is_empty or rect.is_infinite:
                        continue  # entirely off the page (or a sliver on its edge): nothing to redact
                    page.add_redact_annot(rect, fill=fill)
                    targets.append((page_index, rect))
                    added += 1
                if added:
                    page.apply_redactions(**_redaction_flags(mu))
            finally:
                if original_rotation:
                    page.set_rotation(original_rotation)

        # 3. Scrub metadata and save without any encryption.
        doc.set_metadata({})
        doc.del_xml_metadata()
        doc.save(
            str(output_tmp),
            garbage=4,
            deflate=True,
            clean=True,
            encryption=mu.PDF_ENCRYPT_NONE,
        )
    finally:
        doc.close()

    # 4. Verify on the saved file, not on the in-memory document.
    if targets and not _verify_empty(output_tmp, targets):
        discard_output(job_dir)
        raise TaskFailure(ErrorCode.REDACTION_VERIFY_FAILED, VERIFY_FAILED_MESSAGE)

    # 5. Publish.
    publish_output(job_dir)


def _verify_empty(path: Path, targets: list[tuple[int, Any]]) -> bool:
    import pymupdf

    mu: Any = pymupdf
    saved = mu.open(stream=path.read_bytes(), filetype="pdf")
    try:
        for page_index, rect in targets:
            page = saved[page_index]
            if page.rotation:
                page.set_rotation(0)  # in memory only; targets are canonical (unrotated) rects
            if page.get_text("text", clip=rect).strip():
                return False
        return True
    finally:
        saved.close()


if __name__ == "__main__":
    sys.exit(task_main(run))
