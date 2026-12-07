"""Small PDF builders for tests. Committed binary fixtures arrive in M4.6."""

from __future__ import annotations

import pymupdf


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


def make_corrupt_pdf() -> bytes:
    return b"%PDF-1.7\n" + b"\x00garbage\xff" * 200
