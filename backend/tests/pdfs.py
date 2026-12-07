"""Small PDF and HTML builders for tests.

M4.6 decision: fixtures are generated in code instead of committed as binaries. They are small,
deterministic, and the test that uses one shows exactly what it contains.
"""

from __future__ import annotations

import random
from typing import Any

import pymupdf

mu: Any = pymupdf

SECRET = "TOPSECRET-4711"
PUBLIC = "PUBLIC-TEXT-0815"


def make_pdf(pages: int = 1, text: str = "Hello fixture") -> bytes:
    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page()
        page.insert_text((72, 72), f"{text} {i}")
    data: bytes = doc.tobytes()
    doc.close()
    return data


def make_encrypted_pdf(user_pw: str = "user", owner_pw: str = "owner") -> bytes:
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "secret")
    data: bytes = doc.tobytes(
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        user_pw=user_pw,
        owner_pw=owner_pw,
        permissions=pymupdf.PDF_PERM_PRINT,
    )
    doc.close()
    return data


def make_owner_only_encrypted_pdf() -> bytes:
    """Opens without a password, but still carries /Encrypt (rejected by v1)."""
    return make_encrypted_pdf(user_pw="", owner_pw="owner")


def make_corrupt_pdf() -> bytes:
    return b"%PDF-1.7\n" + b"\x00garbage\xff" * 200


def make_text_pdf(
    *,
    pages: int = 1,
    rotation: int = 0,
    secret: str = SECRET,
    public: str = PUBLIC,
    title: str | None = None,
) -> bytes:
    """Each page has `secret` at (72, 100) and `public` at (72, 300), in unrotated page space.

    `rotation` is applied after the text is placed, so the canonical (unrotated, top-left)
    coordinates of both strings are the same for every rotation.
    """
    doc = mu.open()
    for _ in range(pages):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 100), secret, fontsize=12)
        page.insert_text((72, 300), public, fontsize=12)
        if rotation:
            page.set_rotation(rotation)
    if title:
        doc.set_metadata({"title": title, "author": title})
    data: bytes = doc.tobytes()
    doc.close()
    return data


def canonical_rect(pdf: bytes, page_index: int, needle: str, pad: float = 2.0) -> dict[str, float]:
    """Where `needle` sits on the unrotated page, as a redact region dict (x, y, w, h)."""
    doc = mu.open(stream=pdf, filetype="pdf")
    try:
        page = doc[page_index]
        page.set_rotation(0)  # in memory only: search in the unrotated, top-left space
        (hit,) = page.search_for(needle)
        return {
            "page": page_index,
            "x": max(0.0, hit.x0 - pad),
            "y": max(0.0, hit.y0 - pad),
            "w": hit.width + 2 * pad,
            "h": hit.height + 2 * pad,
        }
    finally:
        doc.close()


def _noise_pixmap(width: int, height: int, *, alpha: bool = False, seed: int = 0) -> Any:
    rng = random.Random(seed)  # noqa: S311 - test data, not crypto
    channels = 4 if alpha else 3
    samples = bytearray(rng.randbytes(width * height * channels))
    if alpha:
        samples[3::4] = b"\xff" * (width * height)  # opaque, but still stored with an SMask
    return mu.Pixmap(mu.csRGB, width, height, bytes(samples), alpha)


def make_image_pdf(*, size_px: int = 800, placed_pt: float = 100.0, alpha: bool = False) -> bytes:
    """One page with one noisy RGB image of `size_px` square, drawn `placed_pt` wide.

    The default is 800 px over 100 pt, which is 576 DPI: above every compress preset.
    """
    doc = mu.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 72), "Image fixture")
    rect = mu.Rect(72, 100, 72 + placed_pt, 100 + placed_pt)
    page.insert_image(rect, pixmap=_noise_pixmap(size_px, size_px, alpha=alpha))
    data: bytes = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return data


SCANNED_WORDS = ("HYBRID", "SCANNED", "DOCUMENT")


def make_scanned_pdf(dpi: int = 300) -> bytes:
    """A page that is only a greyscale picture of large text: no text layer, like a scan.

    The words in SCANNED_WORDS are drawn at 36 pt so Tesseract reads them reliably.
    """
    source = mu.open()
    page = source.new_page(width=612, height=792)
    for i, word in enumerate(SCANNED_WORDS):
        page.insert_text((72, 150 + i * 80), word, fontsize=36)
    pix = page.get_pixmap(dpi=dpi, colorspace=mu.csGRAY)
    source.close()

    doc = mu.open()
    scan = doc.new_page(width=612, height=792)
    scan.insert_image(scan.rect, pixmap=pix)
    data: bytes = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return data


def image_sizes(pdf: bytes) -> list[tuple[int, int]]:
    """(width, height) in pixels of every image on page 0."""
    doc = mu.open(stream=pdf, filetype="pdf")
    try:
        return [(info[2], info[3]) for info in doc[0].get_images(full=True)]
    finally:
        doc.close()


def expanded_bytes(pdf: bytes) -> bytes:
    """The PDF re-serialized with every stream decompressed, for raw-content searches."""
    doc = mu.open(stream=pdf, filetype="pdf")
    try:
        data: bytes = doc.tobytes(expand=255)
        return data
    finally:
        doc.close()


def page_text(pdf: bytes, page_index: int = 0) -> str:
    doc = mu.open(stream=pdf, filetype="pdf")
    try:
        text: str = doc[page_index].get_text("text")
        return text
    finally:
        doc.close()


TINY_PNG_DATA_URL = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)

SAMPLE_HTML = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Sample</title>
<style>h1 {{ color: #333 }} .box {{ border: 1px solid #000; padding: 4mm }}</style>
</head><body>
<h1>Invoice</h1>
<div class="box">Total: 42.00 EUR. Ümlauts and € work.</div>
<img src="{TINY_PNG_DATA_URL}">
</body></html>
"""

HOSTILE_HTML = """<!doctype html>
<html><head><meta charset="utf-8">
<link rel="stylesheet" href="http://example.invalid/evil.css">
<style>@import url("https://example.invalid/import.css");
body { background: url("file:///etc/passwd") }</style>
</head><body>
<p>Hostile fixture</p>
<img src="http://169.254.169.254/latest/meta-data/">
<img src="file:///etc/passwd">
<img src="ftp://example.invalid/x.png">
<img src="relative/secret.png">
<script>document.write("should never run")</script>
</body></html>
"""

HOSTILE_URLS = (
    "http://example.invalid/evil.css",
    "https://example.invalid/import.css",
    "file:///etc/passwd",
    "http://169.254.169.254/latest/meta-data/",
    "ftp://example.invalid/x.png",
)
