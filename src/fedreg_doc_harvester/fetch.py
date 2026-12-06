"""Streaming PDF fetch into a content-addressed store."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

import httpx

from fedreg_doc_harvester.api import is_valid_document_number
from fedreg_doc_harvester.exit_codes import EXIT_SUCCESS, EXIT_UNAVAILABLE
from fedreg_doc_harvester.http import HttpClient
from fedreg_doc_harvester.ledger import Ledger

MAX_PDF_BYTES = 256 * 1024 * 1024
NOT_PDF_ERROR = "body is not a PDF (missing %PDF- magic)"


class _FetchFailure(Exception):
    def __init__(self, error: str, http_status: int | None) -> None:
        self.error = error
        self.http_status = http_status
        super().__init__(error)


@dataclass(frozen=True)
class FetchOptions:
    limit: int | None = None
    max_attempts: int = 3


@dataclass(frozen=True)
class FetchStats:
    attempted: int
    done: int
    failed: int
    skipped_no_pdf: int
    exit_code: int
    warnings: tuple[str, ...] = ()


def _check_declared_length(response: httpx.Response) -> None:
    """Reject an unusable advertised body size before streaming a single byte."""
    content_length = response.headers.get("content-length")
    if content_length is None:
        return
    if not content_length.isascii() or not content_length.isdigit():
        raise _FetchFailure(
            f"invalid Content-Length header: {content_length!r}",
            response.status_code,
        )
    declared = int(content_length)
    if declared > MAX_PDF_BYTES:
        raise _FetchFailure(
            f"body too large: {declared} bytes exceeds {MAX_PDF_BYTES}",
            response.status_code,
        )


def _extend_prefix(prefix: bytes, chunk: bytes, status: int) -> bytes:
    """Grow the leading-byte window and reject bodies that are not PDFs."""
    if len(prefix) >= 5:
        return prefix
    grown = prefix + chunk[: 5 - len(prefix)]
    if len(grown) >= 5 and not grown.startswith(b"%PDF-"):
        raise _FetchFailure(NOT_PDF_ERROR, status)
    return grown


def _write_chunks(
    response: httpx.Response,
    part: Path,
    status: int,
) -> tuple[str, int]:
    """Stream the body to ``part`` while hashing and enforcing the size cap."""
    digest = hashlib.sha256()
    total = 0
    prefix = b""

    with part.open("wb") as handle:
        for chunk in response.iter_bytes():
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_PDF_BYTES:
                raise _FetchFailure(
                    f"body too large: more than {MAX_PDF_BYTES} bytes",
                    status,
                )
            prefix = _extend_prefix(prefix, chunk, status)
            digest.update(chunk)
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())

    if not prefix.startswith(b"%PDF-"):
        raise _FetchFailure(NOT_PDF_ERROR, status)
    return digest.hexdigest(), total


def _stream_to_part(
    http: HttpClient,
    url: str,
    part: Path,
) -> tuple[str, int]:
    part.parent.mkdir(parents=True, exist_ok=True)

    with http.stream(url) as response:
        status = response.status_code
        if not 200 <= status < 300:
            raise _FetchFailure(f"HTTP {status}", status)

        _check_declared_length(response)

        try:
            return _write_chunks(response, part, status)
        except httpx.TransportError as exc:
            raise _FetchFailure(
                f"{type(exc).__name__}: {exc}",
                status,
            ) from exc


def _store_blob(out_dir: Path, part: Path, sha256: str) -> Path:
    destination = out_dir / "files" / sha256[:2] / f"{sha256}.pdf"
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        part.unlink(missing_ok=True)
    else:
        part.replace(destination)
    return destination


def _record_failed_document(
    ledger: Ledger,
    document_number: str,
    url: str,
    *,
    part: Path | None,
    error: str,
    http_status: int | None,
) -> str:
    if part is not None:
        part.unlink(missing_ok=True)
    ledger.record_failure(
        document_number,
        url,
        http_status=http_status,
        error=error,
    )
    return f"fetch: failed {document_number} {url} {error}"


def fetch_documents(  # noqa: PLR0917 - public 0.1.0 signature keeps positional compatibility
    ledger: Ledger,
    http: HttpClient,
    out_dir: Path,
    options: FetchOptions,
) -> FetchStats:
    files_dir = out_dir / "files"
    tmp_dir = files_dir / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    for stale in tmp_dir.glob("*.part"):
        stale.unlink(missing_ok=True)

    skipped_no_pdf = ledger.count_no_pdf()
    candidates = ledger.fetch_candidates(
        max_attempts=options.max_attempts,
        limit=options.limit,
    )

    attempted = 0
    done = 0
    failed = 0
    warnings: list[str] = []

    for candidate in candidates:
        attempted += 1
        document_number = str(candidate["document_number"])
        url = str(candidate["pdf_url"])
        part: Path | None = None

        try:
            if not is_valid_document_number(document_number):
                raise _FetchFailure("invalid document_number", None)
            part = tmp_dir / f"{document_number}.pdf.part"
            sha256, byte_count = _stream_to_part(http, url, part)
            destination = _store_blob(out_dir, part, sha256)
            ledger.mark_done(
                document_number,
                sha256=sha256,
                byte_count=byte_count,
                path=destination.relative_to(out_dir).as_posix(),
            )
        except _FetchFailure as exc:
            warnings.append(
                _record_failed_document(
                    ledger,
                    document_number,
                    url,
                    part=part,
                    error=exc.error,
                    http_status=exc.http_status,
                )
            )
            failed += 1
            continue
        except Exception as exc:  # noqa: BLE001 - isolate per-document failures
            warnings.append(
                _record_failed_document(
                    ledger,
                    document_number,
                    url,
                    part=part,
                    error=f"{type(exc).__name__}: {exc}",
                    http_status=None,
                )
            )
            failed += 1
            continue

        done += 1

    exit_code = EXIT_UNAVAILABLE if attempted >= 1 and done == 0 else EXIT_SUCCESS
    return FetchStats(
        attempted=attempted,
        done=done,
        failed=failed,
        skipped_no_pdf=skipped_no_pdf,
        exit_code=exit_code,
        warnings=tuple(warnings),
    )
