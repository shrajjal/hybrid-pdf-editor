"""Compression child task (design Sections 5.3 and 15.3).

Runs as `python -m app.tasks.compress <job_dir>`.

1. PyMuPDF pass: every image placed above the target DPI is downsampled and re-encoded as JPEG.
   Images with a soft mask are skipped unless the preset is `high`.
2. `doc.save(garbage=4, deflate=True, clean=True)` to an intermediate file.
3. pikepdf pass: object streams plus stream recompression.
4. If the result is not smaller than the input, the input is copied unchanged and `result.json`
   carries `{"note": "no_gain"}`.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

from app.schemas import CompressOptions
from app.storage import INPUT_PDF, OPTIONS_JSON, TASK_TMP_DIR
from app.tasks._common import OUTPUT_TMP, open_input_pdf, publish_output, task_main, write_result

# (target_dpi, jpeg_quality). Kept in sync with CompressService.PRESETS.
PRESETS: dict[str, tuple[int, int]] = {
    "low": (200, 85),
    "medium": (150, 70),
    "high": (100, 50),
}
SMASK_ALLOWED_PRESETS = frozenset({"high"})
NO_GAIN_NOTE = "no_gain"
MIN_IMAGE_SIDE_PX = 16  # tiny images (icons, patterns) are not worth re-encoding
DPI_TOLERANCE = 1.05  # skip images that are only marginally above the target


def resolve_settings(options: CompressOptions) -> tuple[int, int]:
    preset_dpi, preset_quality = PRESETS[options.preset]
    return options.target_dpi or preset_dpi, options.jpeg_quality or preset_quality


def _effective_dpi(width_px: int, height_px: int, bbox: Any) -> float:
    """Pixels per inch of the image as placed. 1 pt = 1/72 in."""
    if bbox.width <= 0 or bbox.height <= 0:
        return 0.0
    return float(min(width_px * 72.0 / bbox.width, height_px * 72.0 / bbox.height))


def downsample_images(doc: Any, target_dpi: int, quality: int, allow_smask: bool) -> int:
    """Replace over-resolution images in place. Returns the number of images replaced."""
    import pymupdf

    mu: Any = pymupdf
    done: set[int] = set()
    replaced = 0
    for page in doc:
        for info in page.get_images(full=True):
            xref, smask, width, height = info[0], info[1], info[2], info[3]
            if xref in done or width < MIN_IMAGE_SIDE_PX or height < MIN_IMAGE_SIDE_PX:
                continue
            if smask and not allow_smask:
                continue
            rects = page.get_image_rects(xref)
            if not rects:
                continue
            # The largest placement decides: downsampling for it is safe for every smaller one.
            dpi = max(_effective_dpi(width, height, r) for r in rects)
            if dpi <= target_dpi * DPI_TOLERANCE:
                continue
            done.add(xref)
            scale = target_dpi / dpi
            new_w = max(1, int(width * scale))
            new_h = max(1, int(height * scale))
            try:
                pix = mu.Pixmap(doc, xref)
                if pix.alpha:
                    pix = mu.Pixmap(pix, 0)  # drop alpha; the SMask (if any) stays separate
                if pix.colorspace is None or pix.colorspace.n not in (1, 3):
                    pix = mu.Pixmap(mu.csRGB, pix)
                small = mu.Pixmap(pix, new_w, new_h, None)
                jpeg = small.tobytes("jpeg", jpg_quality=quality)
                page.replace_image(xref, stream=jpeg)
            except Exception:  # noqa: S112 - unusual colour spaces or filters: keep the original image
                continue
            replaced += 1
    return replaced


def recompress(source: Path, output: Path) -> None:
    import pikepdf

    with pikepdf.open(source) as pdf:
        pdf.remove_unreferenced_resources()
        pdf.save(
            output,
            object_stream_mode=pikepdf.ObjectStreamMode.generate,
            compress_streams=True,
            recompress_flate=True,
        )


def run(job_dir: Path) -> None:
    options = CompressOptions.model_validate_json((job_dir / OPTIONS_JSON).read_bytes())
    target_dpi, quality = resolve_settings(options)
    source = job_dir / INPUT_PDF
    output_tmp = job_dir / OUTPUT_TMP
    work_dir = job_dir / TASK_TMP_DIR
    work_dir.mkdir(exist_ok=True)
    stage1 = work_dir / "compress-stage1.pdf"

    doc = open_input_pdf(source)
    try:
        downsample_images(doc, target_dpi, quality, options.preset in SMASK_ALLOWED_PRESETS)
        doc.save(str(stage1), garbage=4, deflate=True, clean=True)
    finally:
        doc.close()

    try:
        recompress(stage1, output_tmp)
    finally:
        stage1.unlink(missing_ok=True)

    if output_tmp.stat().st_size >= source.stat().st_size:
        shutil.copyfile(source, output_tmp)
        write_result(job_dir, NO_GAIN_NOTE)
    publish_output(job_dir)


if __name__ == "__main__":
    sys.exit(task_main(run))
