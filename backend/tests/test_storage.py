from __future__ import annotations

import io
import uuid
from pathlib import Path

import pytest

from app.errors import AppError
from app.schemas import ErrorCode
from app.storage import Storage, parse_job_id


class AsyncBytes:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    async def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)


@pytest.fixture
def store(tmp_path: Path) -> Storage:
    s = Storage(tmp_path / "storage")
    s.ensure_layout()
    return s


def test_parse_job_id_accepts_canonical_v4() -> None:
    jid = str(uuid.uuid4())
    assert parse_job_id(jid) == jid
    assert parse_job_id(jid.upper()) == jid


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "not-a-uuid",
        "../../etc/passwd",
        str(uuid.uuid1()),
        "{" + str(uuid.uuid4()) + "}",
        "urn:uuid:" + str(uuid.uuid4()),
        str(uuid.uuid4()).replace("-", ""),
        str(uuid.uuid4()) + "/..",
    ],
)
def test_parse_job_id_rejects(bad: str) -> None:
    with pytest.raises(AppError) as exc:
        parse_job_id(bad)
    assert exc.value.code == ErrorCode.INVALID_JOB_ID
    assert exc.value.http_status == 400


def test_job_dir_is_under_jobs(store: Storage) -> None:
    jid = str(uuid.uuid4())
    assert store.job_dir(jid) == store.jobs_root / jid


async def test_stream_upload_writes_atomically(store: Storage) -> None:
    jid = str(uuid.uuid4())
    store.create_job_dir(jid)
    data = b"%PDF-1.7\n" + b"x" * (3 * 1024 * 1024)
    size = await store.stream_upload(jid, "input.pdf", AsyncBytes(data), max_bytes=len(data))
    assert size == len(data)
    assert (store.job_dir(jid) / "input.pdf").read_bytes() == data
    assert not (store.job_dir(jid) / "input.pdf.tmp").exists()


async def test_stream_upload_cap_is_exact(store: Storage) -> None:
    jid = str(uuid.uuid4())
    store.create_job_dir(jid)
    await store.stream_upload(jid, "a.pdf", AsyncBytes(b"x" * 100), max_bytes=100)
    with pytest.raises(AppError) as exc:
        await store.stream_upload(jid, "b.pdf", AsyncBytes(b"x" * 101), max_bytes=100)
    assert exc.value.code == ErrorCode.FILE_TOO_LARGE
    assert exc.value.http_status == 413
    assert sorted(p.name for p in store.job_dir(jid).iterdir()) == ["a.pdf"]


def test_atomic_json_and_meta(store: Storage) -> None:
    jid = str(uuid.uuid4())
    store.create_job_dir(jid)
    store.write_meta(jid, {"task_type": "ocr", "input_bytes": 5})
    assert store.read_meta(jid) == {"task_type": "ocr", "input_bytes": 5}
    assert [p.name for p in store.job_dir(jid).iterdir()] == ["meta.json"]


def test_read_meta_missing_or_corrupt(store: Storage) -> None:
    jid = str(uuid.uuid4())
    store.create_job_dir(jid)
    assert store.read_meta(jid) is None
    (store.job_dir(jid) / "meta.json").write_text("{not json")
    assert store.read_meta(jid) is None


def test_pdf_magic(store: Storage, tmp_path: Path) -> None:
    good = tmp_path / "good.pdf"
    good.write_bytes(b"%PDF-1.4\n...")
    junk_prefix = tmp_path / "prefixed.pdf"
    junk_prefix.write_bytes(b"\x00" * 500 + b"%PDF-1.4")
    too_late = tmp_path / "late.pdf"
    too_late.write_bytes(b"\x00" * 1024 + b"%PDF-1.4")
    not_pdf = tmp_path / "x.png"
    not_pdf.write_bytes(b"\x89PNG\r\n")
    assert store.has_pdf_magic(good)
    assert store.has_pdf_magic(junk_prefix)
    assert not store.has_pdf_magic(too_late)
    assert not store.has_pdf_magic(not_pdf)


def test_utf8_check(store: Storage, tmp_path: Path) -> None:
    ok = tmp_path / "ok.html"
    ok.write_text("<p>héllo</p>", encoding="utf-8")
    bad = tmp_path / "bad.html"
    bad.write_bytes(b"<p>\xff\xfe</p>")
    assert store.is_utf8_text(ok)
    assert not store.is_utf8_text(bad)


def test_trash_and_delete_is_idempotent(store: Storage) -> None:
    jid = str(uuid.uuid4())
    store.create_job_dir(jid)
    (store.job_dir(jid) / "input.pdf").write_bytes(b"%PDF-")
    assert store.trash_and_delete(jid) is True
    assert not store.job_dir_exists(jid)
    assert list(store.trash_root.iterdir()) == []
    assert store.trash_and_delete(jid) is False


def test_disk_and_writable(store: Storage) -> None:
    assert store.disk_free_bytes() > 0
    assert store.is_writable()
    assert [p.name for p in store.root.iterdir() if p.name.startswith(".readyz")] == []
