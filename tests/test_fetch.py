"""Fetch streaming, failure logging, resume, and dedupe tests."""

from __future__ import annotations

import hashlib
import inspect
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import make_upsert, tiny_pdf

import fedreg_doc_harvester.fetch as fetch_module
from fedreg_doc_harvester.exit_codes import EXIT_SUCCESS, EXIT_UNAVAILABLE
from fedreg_doc_harvester.fetch import FetchOptions, fetch_documents
from fedreg_doc_harvester.http import HttpClient
from fedreg_doc_harvester.ledger import Ledger

Handler = Callable[[httpx.Request], httpx.Response]


class RecordingSleep:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


class ExplodingStream(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield b"%PDF-1.4\n"
        raise KeyboardInterrupt


class ChunkStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        yield from self.chunks


class UnreadableStream(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        raise AssertionError("read a body whose Content-Length was rejected")


def _http(handler: Handler, sleep: Any = None) -> HttpClient:
    return HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=sleep or (lambda _: None),
    )


def _options(limit: int | None = None, max_attempts: int = 3) -> FetchOptions:
    return FetchOptions(limit=limit, max_attempts=max_attempts)


def _seed(ledger: Ledger, *numbers: str) -> None:
    ledger.upsert_page([make_upsert(document_number=number) for number in numbers])


def _file(ledger: Ledger, document_number: str) -> tuple[Any, ...]:
    row = ledger.conn.execute(
        """
        SELECT status, sha256, bytes, path, attempts, last_error, last_http_status
        FROM files WHERE document_number = ?
        """,
        (document_number,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_fetch_documents_keeps_public_positional_signature() -> None:
    """0.1.0 callers pass out_dir and options positionally."""
    parameters = inspect.signature(fetch_documents).parameters
    assert [(name, parameter.kind) for name, parameter in parameters.items()] == [
        ("ledger", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        ("http", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        ("out_dir", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        ("options", inspect.Parameter.POSITIONAL_OR_KEYWORD),
    ]


def test_fetch_documents_accepts_positional_arguments(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger, "2026-00001")
    expected = tiny_pdf()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=expected)

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert (stats.attempted, stats.done, stats.failed) == (1, 1, 0)
    assert _file(ledger, "2026-00001")[0] == "done"


def test_happy_path_writes_content_addressed_blob(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger, "2026-00001")
    expected = tiny_pdf()
    digest = hashlib.sha256(expected).hexdigest()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/pdf"},
            content=expected,
        )

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert (stats.attempted, stats.done, stats.failed) == (1, 1, 0)
    assert stats.exit_code == EXIT_SUCCESS
    blob = tmp_path / "files" / digest[:2] / f"{digest}.pdf"
    assert blob.read_bytes() == expected
    status, sha256, byte_count, path, attempts, error, http_status = _file(ledger, "2026-00001")
    assert status == "done"
    assert sha256 == digest
    assert byte_count == len(expected)
    assert path == f"files/{digest[:2]}/{digest}.pdf"
    assert attempts == 0
    assert error is None
    assert http_status is None
    assert not list((tmp_path / "files" / ".tmp").glob("*.part"))


def test_identical_bytes_are_deduped(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger, "2026-00001", "2026-00002")
    expected = tiny_pdf()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=expected)

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert (stats.done, stats.failed) == (2, 0)
    blobs = list((tmp_path / "files").glob("*/*.pdf"))
    assert len(blobs) == 1
    assert _file(ledger, "2026-00001")[3] == _file(ledger, "2026-00002")[3]
    assert not list((tmp_path / "files" / ".tmp").glob("*.part"))


class InvalidPrefixStream(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield b"<html>"
        raise AssertionError("read past an invalid PDF prefix")


def test_non_pdf_magic_is_rejected_before_the_next_chunk(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger, "2026-00001")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=InvalidPrefixStream())

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert (stats.done, stats.failed) == (0, 1)
    error = _file(ledger, "2026-00001")[5]
    assert error is not None
    assert "PDF" in error
    assert not list((tmp_path / "files" / ".tmp").glob("*.part"))


def test_non_pdf_body_fails_and_removes_part(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger, "2026-00001")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>not a pdf</html>")

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert (stats.done, stats.failed) == (0, 1)
    status, _, _, _, attempts, error, http_status = _file(ledger, "2026-00001")
    assert status == "failed"
    assert attempts == 1
    assert error is not None
    assert "PDF" in error
    assert http_status == 200
    assert not list((tmp_path / "files" / ".tmp").glob("*.part"))
    failures = ledger.conn.execute(
        "SELECT document_number, http_status, error FROM fetch_failures"
    ).fetchall()
    assert len(failures) == 1
    assert failures[0][0] == "2026-00001"
    assert failures[0][1] == 200


def test_invalid_pdf_url_is_a_per_document_failure(ledger: Ledger, tmp_path: Path) -> None:
    ledger.upsert_page(
        [
            make_upsert(
                document_number="2026-00001",
                pdf_url="https://[::1",
            )
        ]
    )
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=tiny_pdf())

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert calls == []
    assert (stats.attempted, stats.done, stats.failed) == (1, 0, 1)
    assert stats.exit_code == EXIT_UNAVAILABLE
    error = _file(ledger, "2026-00001")[5]
    assert error is not None
    assert "InvalidURL" in error


def test_oversized_content_length_fails_before_streaming(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger, "2026-00001")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Length": str(fetch_module.MAX_PDF_BYTES + 1)},
            stream=ChunkStream([b"%PDF-1.4\n"]),
        )

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert (stats.done, stats.failed) == (0, 1)
    assert _file(ledger, "2026-00001")[4] == 1
    assert not list((tmp_path / "files" / ".tmp").glob("*.part"))


@pytest.mark.parametrize("declared", ["", "-1", "abc", "1_0", " 12 "])
def test_malformed_content_length_fails_closed_before_streaming(
    ledger: Ledger, tmp_path: Path, declared: str
) -> None:
    _seed(ledger, "2026-00001")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Length": declared},
            stream=UnreadableStream(),
        )

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert (stats.done, stats.failed) == (0, 1)
    status, _, _, _, attempts, error, http_status = _file(ledger, "2026-00001")
    assert status == "failed"
    assert attempts == 1
    assert error is not None
    assert "Content-Length" in error
    assert http_status == 200
    assert not list((tmp_path / "files" / ".tmp").glob("*.part"))


def test_oversized_stream_fails_when_length_header_absent(
    ledger: Ledger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(ledger, "2026-00001")
    monkeypatch.setattr(fetch_module, "MAX_PDF_BYTES", 10)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=ChunkStream([b"%PDF-1.4\n", b"0123456789"]),
        )

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert (stats.done, stats.failed) == (0, 1)
    assert not list((tmp_path / "files" / ".tmp").glob("*.part"))


def test_one_404_among_successes_returns_failure_warning_and_succeeds(
    ledger: Ledger, tmp_path: Path
) -> None:
    _seed(ledger, "2026-00001", "2026-00002")
    expected = tiny_pdf()

    def handler(request: httpx.Request) -> httpx.Response:
        if "2026-00002" in str(request.url):
            return httpx.Response(404, text="missing")
        return httpx.Response(200, content=expected)

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert (stats.attempted, stats.done, stats.failed) == (2, 1, 1)
    assert stats.exit_code == EXIT_SUCCESS
    assert _file(ledger, "2026-00002")[0] == "failed"
    assert _file(ledger, "2026-00002")[6] == 404
    assert len(stats.warnings) == 1
    assert "fetch: failed 2026-00002" in stats.warnings[0]
    assert "404" in stats.warnings[0]


def test_four_http_tries_increment_attempts_once(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger, "2026-00001")
    attempts: list[int] = []
    sleep = RecordingSleep()

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(500, text="down")

    stats = fetch_documents(ledger, _http(handler, sleep), tmp_path, _options())
    assert len(attempts) == 4
    assert sleep.calls == [2, 4, 8]
    assert stats.failed == 1
    assert _file(ledger, "2026-00001")[4] == 1
    failures = ledger.conn.execute("SELECT COUNT(*) FROM fetch_failures").fetchone()[0]
    assert failures == 1


def test_store_blob_failure_is_per_document_failure(
    ledger: Ledger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(ledger, "2026-00001")
    original_store = fetch_module._store_blob  # pyright: ignore[reportPrivateUsage]
    calls = 0

    def flaky_store(*args: Any, **kwargs: Any) -> Path:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("disk unavailable")
        return original_store(*args, **kwargs)

    monkeypatch.setattr(fetch_module, "_store_blob", flaky_store)  # pyright: ignore[reportPrivateUsage]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=tiny_pdf())

    first = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert first.failed == 1
    assert not list((tmp_path / "files" / ".tmp").glob("*.part"))

    second = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert second.done == 1
    assert _file(ledger, "2026-00001")[0] == "done"


def test_mark_done_failure_leaves_blob_for_next_run_dedupe(
    ledger: Ledger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(ledger, "2026-00001")
    expected = tiny_pdf()
    digest = hashlib.sha256(expected).hexdigest()
    original = ledger.mark_done
    calls = 0

    def flaky_mark_done(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("database is locked")
        original(*args, **kwargs)

    monkeypatch.setattr(ledger, "mark_done", flaky_mark_done)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=expected)

    first = fetch_documents(ledger, _http(handler), tmp_path, _options())
    blob = tmp_path / "files" / digest[:2] / f"{digest}.pdf"
    assert first.failed == 1
    assert first.exit_code == EXIT_UNAVAILABLE
    assert blob.exists()
    assert _file(ledger, "2026-00001")[0] == "failed"
    assert not list((tmp_path / "files" / ".tmp").glob("*.part"))

    second = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert second.done == 1
    assert blob.exists()
    assert _file(ledger, "2026-00001")[0] == "done"
    assert not list((tmp_path / "files" / ".tmp").glob("*.part"))


def test_kill_mid_stream_leaves_part_then_next_run_resumes(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger, "2026-00001")
    expected = tiny_pdf()
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(200, stream=ExplodingStream())
        return httpx.Response(200, content=expected)

    client = _http(handler)
    with pytest.raises(KeyboardInterrupt):
        fetch_documents(ledger, client, tmp_path, _options())

    parts = list((tmp_path / "files" / ".tmp").glob("*.part"))
    assert len(parts) == 1

    stats = fetch_documents(ledger, client, tmp_path, _options())
    assert stats.done == 1
    assert not list((tmp_path / "files" / ".tmp").glob("*.part"))
    assert _file(ledger, "2026-00001")[0] == "done"


def test_stale_part_files_are_deleted_at_startup(ledger: Ledger, tmp_path: Path) -> None:
    tmp = tmp_path / "files" / ".tmp"
    tmp.mkdir(parents=True)
    stale = tmp / "leftover.pdf.part"
    stale.write_bytes(b"%PDF-partial")

    stats = fetch_documents(
        ledger,
        _http(lambda _: httpx.Response(500)),
        tmp_path,
        _options(),
    )
    assert stats.attempted == 0
    assert not stale.exists()


def test_max_attempts_skips_failed_rows(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger, "2026-00001")
    ledger.conn.execute(
        "UPDATE files SET status = 'failed', attempts = 3 WHERE document_number = ?",
        ("2026-00001",),
    )
    ledger.conn.commit()

    stats = fetch_documents(
        ledger,
        _http(lambda _: httpx.Response(500)),
        tmp_path,
        _options(max_attempts=3),
    )
    assert (stats.attempted, stats.done, stats.failed) == (0, 0, 0)
    assert stats.exit_code == EXIT_SUCCESS


def test_every_transport_failure_exits_unavailable(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger, "2026-00001")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert (stats.attempted, stats.done, stats.failed) == (1, 0, 1)
    assert stats.exit_code == EXIT_UNAVAILABLE
    status, _, _, _, attempts, error, http_status = _file(ledger, "2026-00001")
    assert status == "failed"
    assert attempts == 1
    assert error is not None
    assert http_status is None


def test_invalid_document_number_fails_without_writing(ledger: Ledger, tmp_path: Path) -> None:
    now = "2026-11-28T12:00:00+00:00"
    ledger.conn.execute(
        """
        INSERT INTO documents (
            document_number, publication_date, type, title, pdf_url, raw_json,
            content_hash, first_seen_at, last_seen_at, last_changed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "bad/name",
            "2026-11-20",
            "Notice",
            "Bad",
            "https://www.govinfo.gov/bad.pdf",
            "{}",
            "hash",
            now,
            now,
            now,
        ),
    )
    ledger.conn.execute(
        """
        INSERT INTO files (document_number, pdf_url, status, attempts)
        VALUES (?, ?, 'pending', 0)
        """,
        ("bad/name", "https://www.govinfo.gov/bad.pdf"),
    )
    ledger.conn.commit()

    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=tiny_pdf())

    stats = fetch_documents(ledger, _http(handler), tmp_path, _options())
    assert stats.failed == 1
    assert calls == []
    assert not list((tmp_path / "files").rglob("*.part"))
    assert _file(ledger, "bad/name")[4] == 1


def test_blob_shared_by_two_documents_survives_one_reset(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger, "2026-00001", "2026-00002")
    expected = tiny_pdf()
    digest = hashlib.sha256(expected).hexdigest()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=expected)

    fetch_documents(ledger, _http(handler), tmp_path, _options())
    blob = tmp_path / "files" / digest[:2] / f"{digest}.pdf"
    assert blob.exists()

    new_url = "https://www.govinfo.gov/content/pkg/FR-2026-11-21/pdf/2026-00001.pdf"
    ledger.upsert_page([make_upsert(document_number="2026-00001", pdf_url=new_url)])
    assert _file(ledger, "2026-00001")[0] == "pending"
    assert _file(ledger, "2026-00002")[0] == "done"
    assert blob.exists()
    assert _file(ledger, "2026-00002")[3] == f"files/{digest[:2]}/{digest}.pdf"
